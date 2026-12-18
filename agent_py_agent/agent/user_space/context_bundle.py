
# LLM: 主上下文包只持久化运行引用与结构化合同；快照单次私有原子写，最新选择用整数文件时间并显式处理同代副本同时间片。
# 模块用途: 构造本轮主上下文包，必要时保存快照并把目录符号链接风险记入结构化日志。
from __future__ import annotations

import json
import logging
import time as time_module
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..common.json_io import (
    PrivateDirectoryChainResult,
    ensure_private_directory_chain,
    read_json_object_report,
    write_private_text_file_if_changed,
)
from ..common.tool_output_paths import tool_output_index_marks, tool_output_root
from ..memory_archive.compact_tool_output_refs import CarriedIndexSource
from .context_bundle_contracts import (
    finalize_context_bundle_contracts,
    main_context_contract_sections,
)
from .context_bundle_rendering import render_markdown_bundle, render_prompt_section
from .home_layout import safe_task_slug

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class MainContextBundleRequest:
    root: str | Path
    home_paths: Any | None
    user_prompt: str
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    source: str = "run"
    context_scope: str = "default"
    save: bool = True
    memory_count: int = 0
    runtime_injection_count: int = 0
    routed_required_read_paths: tuple[str, ...] = ()
    routed_candidate_paths: tuple[str, ...] = ()
    # 本轮实际注入记忆的来源清单（编号/版本/种类/baseline 或 supplement）与记忆决策发现码；只写文件，不进提示。
    recalled_refs: tuple[dict[str, object], ...] = ()
    recall_findings: tuple[str, ...] = ()
    resume_context_injected: bool = False
    task_attributes: dict | None = None
    workspace_roots: tuple[str, ...] = ()
    write_boundary: dict | None = None
    tool_runtime_snapshot: object | None = None
    tool_runtime_errors: tuple[dict[str, object], ...] = ()
    artifact_refs: tuple[str, ...] = ()
    owner_type: str = "main_agent"
    owner_id: str = "root"
    root_run_id: str = ""
    parent_run_id: str = ""
    created_at: str | None = None
    # 回合起点的 owner 工具输出主索引标记（tool_output_index_marks）；只供收尾跳过旧前缀，不进提示。
    tool_index_marks: dict[str, list[int]] | None = None
    tool_index_sources: tuple[CarriedIndexSource, ...] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class MainContextBundleResult:
    prompt_section: str
    json_path: str = ""
    markdown_path: str = ""
    bundle: dict[str, object] | None = None


# LLM: 快照只在 save 且有 owner home 时落盘；目录链只准备一次、路径先算好，渲染与定稿在内存收敛，
#   每个快照文件（含 latest 副本）只写一遍，latest 直接用内存文本，不再读回或重写。
# 函数用途: 构造主上下文包；按需写入私有快照，并保留原有提示段、路径和文件字节。
def build_main_context_bundle(request: MainContextBundleRequest) -> MainContextBundleResult:
    bundle = _bundle_payload(request)
    prompt_section = render_prompt_section(bundle, json_path="")
    bundle = finalize_context_bundle_contracts(bundle, prompt_section)
    prompt_section = render_prompt_section(bundle, json_path="")
    bundle = finalize_context_bundle_contracts(bundle, prompt_section)
    if not request.save or request.home_paths is None:
        return MainContextBundleResult(prompt_section=prompt_section, bundle=bundle)
    directory_result = _prepare_snapshot_directory(request)
    json_path, markdown_path = _snapshot_paths(request, directory_result)
    if "tool_index_marks" in bundle:
        bundle = _carried_tool_index_window(bundle, json_path)
    prompt_section = render_prompt_section(bundle, json_path=str(json_path))
    bundle = finalize_context_bundle_contracts(bundle, prompt_section)
    prompt_section = render_prompt_section(bundle, json_path=str(json_path))
    _write_bundle_files(json_path, markdown_path, bundle, directory_result)
    return MainContextBundleResult(
        prompt_section=prompt_section,
        json_path=str(json_path),
        markdown_path=str(markdown_path),
        bundle=bundle,
    )


# LLM: Compact 自动续跑按同一 stem 重写快照（跨零点则落到新日期目录）；同 scope 旧快照在时沿用其标记与起点，
#   明确来源保留首片标记并合入新来源；旧件不可读时保留来源并报告不完整，不静默展开历史目录。
# 函数用途: 让同一 scope 重建的上下文包继承最早一片的工具索引读取窗口。
def _carried_tool_index_window(bundle: dict[str, object], json_path: Path) -> dict[str, object]:
    try:
        earlier = json_path.parent.with_name((date.fromisoformat(json_path.parent.name) - timedelta(days=1)).isoformat())
    except ValueError:
        earlier = json_path.parent
    from .turn_file_pack import read_packed_turn_files

    priors = tuple(dict.fromkeys((json_path, earlier / json_path.name)))
    # 旧片可能已结算打包：原件缺失的几片一次查本户月段，读回原字节与原 mtime；原件在时照旧读原件。
    try:
        packed = read_packed_turn_files(prior for prior in priors if not prior.exists())
    except OSError:
        packed = {}
    for prior in priors:
        loose = prior.exists()
        if not loose and prior not in packed:
            continue
        source = prior if loose else packed[prior]
        old = read_json_object_report(source, context="context_bundle.prior_window").payload or {}
        if old and old.get("scope") != bundle.get("scope"):
            continue
        marks, since = old.get("tool_index_marks"), old.get("tool_index_since_ns")
        try:
            since = since if type(since) is int else (prior.stat().st_mtime_ns if loose else packed[prior].mtime_ns)
        except OSError:
            marks = None
        rest = {key: value for key, value in bundle.items() if key not in ("tool_index_marks", "tool_index_since_ns")}
        if bundle.get("tool_index_sources_complete") is True:
            inherited = {key: [0, 0, 0] for key in bundle["tool_index_marks"]}
            inherited.update(marks if isinstance(marks, dict) else {})
            rest["tool_index_marks"] = inherited
            rest["tool_index_sources_complete"] = old.get("tool_index_sources_complete") is True and isinstance(marks, dict)
            if type(since) is int:
                rest["tool_index_since_ns"] = since
            return rest
        return {**rest, "tool_index_marks": marks, "tool_index_since_ns": since} if isinstance(marks, dict) else rest
    return bundle


def latest_main_context_bundle_path(home_paths: Any | None) -> str:
    if home_paths is None:
        return ""
    base = _memory_archive_root(home_paths) / "snapshots" / "context_bundles"
    if not base.exists():
        return ""
    candidates = _latest_bundle_candidates(base)
    return str(candidates[0]) if candidates else ""


def _bundle_payload(request: MainContextBundleRequest) -> dict[str, object]:
    home_paths = request.home_paths
    created_at = request.created_at or _now_iso()
    payload = {
        "schema": "main_context_bundle.v1",
        "version": 1,
        "created_at": created_at,
        "identity": _identity_payload(request),
        "scope": _scope_payload(request),
        "workspace_refs": _workspace_refs(request, home_paths),
        "task": _task_payload(request),
        "memory_refs": _memory_refs(request, home_paths),
        "recovery_refs": _recovery_refs(request, home_paths),
        "tooling": _tooling_payload(request),
        "next_action": {
            "expected": "build_prompt_and_run_tool_loop",
            "explanation": "Use refs first, read bodies only when needed.",
        },
    }
    payload.update(main_context_contract_sections(request, home_paths))
    if request.tool_index_sources is not None:
        paths = tuple(tool_output_root(source.root) / "index.jsonl" for source in request.tool_index_sources)
        payload["tool_index_marks"] = tool_output_index_marks(request.root, index_paths=paths)
        payload["tool_index_sources_complete"] = True
    elif request.tool_index_marks is not None:
        payload["tool_index_marks"] = dict(request.tool_index_marks)
    return payload


def _identity_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "owner_type": request.owner_type or "main_agent",
        "owner_id": request.owner_id or "root",
        "root_run_id": request.root_run_id or request.run_id,
        "parent_run_id": request.parent_run_id,
        "source": request.source or "run",
    }


def _scope_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "context_scope": request.context_scope or "default",
    }


def _workspace_refs(request: MainContextBundleRequest, home_paths: Any | None) -> dict[str, object]:
    root = str(Path(request.root).resolve())
    if home_paths is None:
        return {"primary_workspace_root": root}
    return {
        "primary_workspace_root": root,
        "my_agent_home": str(Path(home_paths.root).resolve()),
        "owner_id": str(getattr(home_paths, "owner_id", "") or ""),
        "owner_home": _resolved_home_attr(home_paths, "owner_home_dir"),
        "owner_tasks_root": _resolved_home_attr(home_paths, "owner_tasks_dir"),
        "owner_memory_root": _resolved_home_attr(home_paths, "owner_memory_dir"),
        "owner_artifacts_root": _resolved_home_attr(home_paths, "owner_artifacts_dir"),
    }


def _task_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "user_prompt_preview": _preview(request.user_prompt, max_chars=240),
        "attributes": dict(request.task_attributes or {}),
    }


# LLM: 只放记忆相关的引用、计数与来源清单，不含记忆正文；recalled_refs/recall_findings 只写上下文包文件，
#   提示段只渲染 related_memory_count，新增字段不改变模型可见字节。
# 函数用途: 生成上下文包的 memory_refs 段，供恢复与真实验收核对本轮注入了哪些记忆、来自哪条召回路径。
def _memory_refs(request: MainContextBundleRequest, home_paths: Any | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "related_memory_count": int(request.memory_count),
        "routed_required_read_paths": list(request.routed_required_read_paths),
        "routed_candidate_paths": list(request.routed_candidate_paths),
        "recalled_refs": [dict(item) for item in request.recalled_refs],
        "recall_findings": list(request.recall_findings),
    }
    if home_paths is not None:
        payload.update(
            {
                "owner_daily_memory_root": _resolved_home_attr(home_paths, "owner_memory_daily_dir"),
                "owner_key_memory_path": _resolved_home_attr(home_paths, "owner_memory_md"),
                "owner_lessons_root": _resolved_home_attr(home_paths, "owner_memory_lessons_dir"),
                "owner_indexes_root": _resolved_home_attr(home_paths, "owner_memory_indexes_dir"),
            }
        )
    return payload


def _resolved_home_attr(home_paths: Any, attr: str) -> str:
    raw = getattr(home_paths, attr, None)
    return str(Path(raw).resolve()) if raw else ""


def _recovery_refs(request: MainContextBundleRequest, home_paths: Any | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "resume_context_injected": bool(request.resume_context_injected),
    }
    if home_paths is not None:
        archive = _memory_archive_root(home_paths)
        payload.update(
            {
                "compact_applies_root": str((archive / "compact_applies").resolve()),
                "snapshots_root": str((archive / "snapshots").resolve()),
                "tokens_root": str((archive / "tokens").resolve()),
            }
        )
    return payload


def _tooling_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "runtime_injection_count_before_bundle": int(request.runtime_injection_count),
        "tool_gateway": "default_tool_registry",
    }


# LLM: 目录链准备与符号链接警告只做一次；警告只记账，不让可选快照拖垮回合。
# 函数用途: 准备当天快照目录并记录符号链接警告，返回供单次写入复用的目录结果。
def _prepare_snapshot_directory(request: MainContextBundleRequest) -> PrivateDirectoryChainResult:
    archive = _memory_archive_root(request.home_paths)
    base = archive / "snapshots" / "context_bundles" / date.today().isoformat()
    directory_result = ensure_private_directory_chain(archive, base)
    if directory_result.warning:
        warning = directory_result.warning
        _LOGGER.warning(
            "context bundle snapshot directory permissions skipped reason_code=%s path=%s",
            warning["reason_code"],
            warning["path"],
            extra={
                "reason_code": warning["reason_code"],
                "severity": warning["severity"],
                "path": warning["path"],
                "structured_warning": warning,
            },
        )
    return directory_result


# LLM: 路径在写之前就能确定（stem 只依赖请求标识）；先算好路径，才能一次渲染定稿、每文件只写一遍。
# 函数用途: 由目录准备结果与请求标识计算本回合 JSON/Markdown 快照的最终路径。
def _snapshot_paths(
    request: MainContextBundleRequest,
    directory_result: PrivateDirectoryChainResult,
) -> tuple[Path, Path]:
    base = directory_result.directory
    stem = _bundle_stem(request)
    return base / f"{stem}.json", base / f"{stem}.md"


# LLM: 快照的最终字节只由定稿后的 bundle 决定；json/md 与两个 latest 副本都用内存文本各写一遍，不读回、不重写。
#   同一 stem 重建出逐字节相同的快照时（磁盘已是同内容的私有文件）跳过替换与刷盘，磁盘内容不变即崩溃语义不变。
# 函数用途: 把定稿后的快照 JSON/Markdown 与 latest 副本各写一遍（私有原子写，内容未变则跳过）。
def _write_bundle_files(
    json_path: Path,
    markdown_path: Path,
    bundle: dict[str, object],
    directory_result: PrivateDirectoryChainResult,
) -> None:
    json_text = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True)
    markdown_text = render_markdown_bundle(bundle, json_path=str(json_path))
    write_private_text_file_if_changed(json_path, json_text, ensure_parent_private=False)
    write_private_text_file_if_changed(markdown_path, markdown_text, ensure_parent_private=False)
    _write_latest_copies(directory_result, json_text, markdown_text)


# LLM: latest 副本直接写内存文本，不把刚写的文件读回来；准备结果显式携带归档根，不遍历或 chmod 目录链。
# 函数用途: 用同一份内存文本刷新两个 latest 文件，只做私有原子写（内容未变则跳过）。
def _write_latest_copies(
    directory_result: PrivateDirectoryChainResult,
    json_text: str,
    markdown_text: str,
) -> None:
    relative_base = directory_result.directory.relative_to(directory_result.root)
    latest_json = directory_result.root / relative_base / "latest_context_bundle.json"
    latest_markdown = directory_result.root / relative_base / "latest_context_bundle.md"
    write_private_text_file_if_changed(latest_json, json_text, ensure_parent_private=False)
    write_private_text_file_if_changed(latest_markdown, markdown_text, ensure_parent_private=False)


def _memory_archive_root(home_paths: Any) -> Path:
    owner_home = getattr(home_paths, "owner_home_dir", None)
    if owner_home:
        return Path(owner_home) / "memory_archive"
    return Path(home_paths.memory_archive_dir)


# LLM: 最新选择仍只读取当前owner快照；整数mtime保留文件系统精度，同目录同时间片优先已发布latest副本，不回退其它owner。
# 函数用途: 稳定排列归档与最新副本；旧日副本不能因名称优先级越过同时间片的新目录归档。
def _latest_bundle_candidates(base: Path) -> list[Path]:
    latest = [path for path in base.glob("*/latest_context_bundle.json") if path.is_file()]
    regular = [
        path
        for path in base.glob("*/*.json")
        if path.is_file() and not path.name.startswith("latest_context_bundle")
    ]
    return sorted(
        [*latest, *regular],
        key=lambda item: (
            _safe_mtime(item), str(item.parent), item.name == "latest_context_bundle.json", item.name,
        ),
        reverse=True,
    )


def _bundle_stem(request: MainContextBundleRequest) -> str:
    raw = request.request_id or request.run_id or request.task_id or f"context-{time_module.time_ns()}"
    return safe_task_slug(raw, max_chars=120)


def _preview(value: object, *, max_chars: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars].rstrip()}..."


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# LLM: 不把纳秒先转浮点秒，避免相邻快照被舍入成同一代；IO失败仍沿原排序最低值，不伪造文件存在。
# 函数用途: 只读快照修改时间，保留整数精度且不改变CLI读取错误合同。
def _safe_mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


__all__ = [
    "MainContextBundleRequest",
    "MainContextBundleResult",
    "build_main_context_bundle",
    "latest_main_context_bundle_path",
]
