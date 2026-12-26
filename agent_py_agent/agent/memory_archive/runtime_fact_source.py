
from __future__ import annotations

"""run-local fact source writer for compact/resume and model-call observability.

Run phase facts are derived from current protocol statuses only; old success
aliases remain raw text so compact cannot silently finish a live run.  Model
call counts are copied from the canonical call ledger; this module never
reconstructs attempts from prose or transport logs.
"""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..common.json_io import (
    locked_json_path,
    private_text_file_matches,
    write_private_text_file_atomic,
)
from ..common.nofollow_fs import ensure_private_dir
from ..common.safe_id import safe_id
from ..common.value_parsing import dedupe_strings
from ..run_intent import _MAX_FACT_FILES, build_run_intent, run_intent_payload
from ..run_intent_index import read_locator, update_locator
from ..user_space import kept_files
from .runtime_workspace_outputs import run_intent_has_desired_outputs, runtime_desired_outputs

# 本版首次建立的每轮运行事实带这条归属标记，写入后不再改；打包只认带标记的事实。旧版写的、或建立时
# 读不清有无前件的事实都没有标记，永远留散件（主人 12-17：旧件只保证能读，不改成新格式）。
TURN_PACK_ORIGIN_KEY = "turn_pack_origin"
TURN_PACK_ORIGIN = "new_turn.v1"


@dataclass(frozen=True)
class RuntimeFactSourceRequest:
    root: Path
    request_id: str
    user_prompt: str = ""
    response_text: str = ""
    backend: str = ""
    status: str = "running"
    next_actions: list[str] = field(default_factory=list)
    archive_tool_calls: list[Any] = field(default_factory=list)
    runtime_injections: tuple[str, ...] = ()
    run_id: str = ""
    task_id: str = ""
    source: str = "run"
    phase: str = ""
    tool_rounds: int = 0
    executed_tools: list[str] = field(default_factory=list)
    latest_archive_refs: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    delivery_contract: dict[str, Any] | None = None
    model_calls: dict[str, Any] = field(default_factory=dict)
    incremental: bool = False
    recent_tests_limit: int | None = None
    cached_run_intent: dict[str, Any] | None = None
    # 独立收尾默认耐久。进度和同库另有收口提交的主回合可显式延后同步。
    durable: bool = True


@dataclass(frozen=True)
class ApprovedRuntimeFactSourceRequest:
    root: Path
    fact_id: str
    goal: str
    next_actions: list[str]
    acceptance: list[str]
    constraints: list[str]
    latest_tests: list[str]
    source_apply_id: str = ""


@dataclass(frozen=True)
class RuntimeFactTerminalRequest:
    root: Path
    request_id: str
    status: str
    error: dict[str, Any] = field(default_factory=dict)


# LLM: 同一事实根只保留一个目录外的锁；锁序固定为家族锁、单事实锁、locator发布。
# 函数用途: 给三个事实写入口和目录退休提供不会随单事实删除的共同互斥锚点。
def _runtime_fact_fence_path(facts_dir: Path) -> Path:
    return facts_dir.parent / f".{facts_dir.name}.lifecycle"


def _read_existing_kept_fact(path: Path) -> tuple[dict[str, Any], bytes | None, int | None]:
    hit = kept_files.read_with_stat(path)
    if hit is not None:
        raw, kstat = hit
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):  # absent: corrupt non-durable progress row treated as empty prior
            return {}, raw, kstat.st_mtime_ns
        return (payload if isinstance(payload, dict) else {}), raw, kstat.st_mtime_ns
    data = _packed_prior(path)
    if data is None:
        return {}, None, None
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):  # absent: unreadable packed prior payload treated as empty prior
        return {}, data, None
    return (payload if isinstance(payload, dict) else {}), data, None


def _kept_progress_unchanged(
    facts_dir: Path,
    dir_name: str,
    existing_bytes: bytes | None,
    existing_mtime_ns: int | None,
    target_bytes: bytes,
) -> bool:
    if existing_bytes is None or existing_mtime_ns is None or existing_bytes != target_bytes:
        return False
    rows, errors = read_locator(facts_dir, limit=_MAX_FACT_FILES)
    return not errors and any(  # 排在最前面的那一行可以比事实自己的时间旧（见 update_locator）
        row.get("directory") == dir_name and (place == 0 or row.get("updated_at_ns") == existing_mtime_ns)
        for place, row in enumerate(rows)
    )


# LLM: 同一owner/task-local根内先发布原子事实，再原子更新有界locator；不改变请求公开签名。
#   延后同步时，与已存行逐字节相同且 locator 已指向当前版本才可整次跳过。
#   独立耐久写从不跳过。坏/缺 task.json 由读者按缺失处理。
# 函数用途: 写本轮事实并让写工具能直接定位运行意图。
def write_runtime_fact_source(request: RuntimeFactSourceRequest) -> str:
    if not request.request_id:
        return ""
    root = request.root / "memory_archive" / "runtime_facts" / _safe_id(request.request_id)
    task_path = root / "task.json"
    kept_ref = kept_files.active_ref(task_path)
    if kept_ref is not None:
        with locked_json_path(task_path):
            existing_doc, existing_bytes, existing_mtime_ns = _read_existing_kept_fact(task_path)
            previous = existing_doc if request.incremental else None
            fact_doc = _runtime_fact_payload(request, previous=previous)
            if existing_bytes is None or existing_doc.get(TURN_PACK_ORIGIN_KEY) == TURN_PACK_ORIGIN:
                fact_doc[TURN_PACK_ORIGIN_KEY] = TURN_PACK_ORIGIN
            encoded = _fact_text(fact_doc).encode("utf-8")
            if not request.durable and _kept_progress_unchanged(
                root.parent, root.name, existing_bytes, existing_mtime_ns, encoded
            ):
                return str(root)
            with kept_files.transaction(kept_ref.root, scope="user", durable=request.durable):
                # 取得写权后再取时间，等待期间别的运行可能已先发表。
                stamp = time.time_ns()
                kept_files.write(task_path, encoded, mtime_ns=stamp, durable=request.durable)
                update_locator(
                    root.parent,
                    root.name,
                    fact_doc,
                    limit=_MAX_FACT_FILES,
                    durable=request.durable,
                    updated_at_ns=stamp,
                )
        return str(root)

    with locked_json_path(_runtime_fact_fence_path(root.parent)):
        # 目录退休后再获准的写者在同一互斥边界内重建目录，再发布事实与locator。
        ensure_private_dir(root)
        # 按这条记录实际落在哪判断。一个人已启用运行库，并不表示这类事实已完成接管。
        durable = request.durable or request.phase == "final"
        previous = _read_json_dict(task_path) if request.incremental else None
        fact_doc = _runtime_fact_payload(request, previous=previous)
        if _turn_pack_origin(task_path, previous):
            fact_doc[TURN_PACK_ORIGIN_KEY] = TURN_PACK_ORIGIN
        if durable:
            _write_json_atomic(task_path, fact_doc)
        elif _progress_unchanged(root, _fact_text(fact_doc)):
            return str(root)
        else:
            _write_json_atomic(task_path, fact_doc, durable=False)
        update_locator(root.parent, root.name, fact_doc, limit=_MAX_FACT_FILES, durable=durable)
    return str(root)


# LLM: 只在同字节、0600单链接普通文件且locator已有本目录同一mtime行时判定未变；任一条件不满足都重写，不猜测。
# 函数用途: 判断一次进度写是否完全不改变磁盘上的事实与定位页。
def _progress_unchanged(root: Path, text: str) -> bool:
    path = root / "task.json"
    if not private_text_file_matches(path, text):
        return False
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return False
    rows, errors = read_locator(root.parent, limit=_MAX_FACT_FILES)
    return not errors and any(
        row.get("directory") == root.name and row.get("updated_at_ns") == mtime_ns for row in rows
    )


# LLM: 终态保留原进度及意图，更新locator仍限定在同一事实根，不搜索别的运行。
# 函数用途: 结束既有事实并同步其有界定位器。
def update_runtime_fact_terminal(request: RuntimeFactTerminalRequest) -> str:
    """Close an existing live runtime fact without discarding its progress."""
    if not request.request_id:
        return ""
    root = request.root / "memory_archive" / "runtime_facts" / _safe_id(request.request_id)
    path = root / "task.json"
    kept_ref = kept_files.active_ref(path)
    if kept_ref is not None:
        with locked_json_path(path):
            previous, _raw, _mtime_ns = _read_existing_kept_fact(path)
            if not previous:
                return ""
            status = str(request.status or "").strip().lower()
            if status not in {"failed", "cancelled"}:
                raise ValueError(f"unsupported runtime fact terminal status: {request.status!r}")
            run_status = dict(previous.get("run_status")) if isinstance(previous.get("run_status"), dict) else {}
            run_status.update({"status": status, "response_present": False, "error": dict(request.error)})
            progress = (
                dict(previous.get("runtime_progress"))
                if isinstance(previous.get("runtime_progress"), dict)
                else {}
            )
            progress.update({"phase": status, "updated_at": _utc_timestamp()})
            payload = {**previous, "run_status": run_status, "runtime_progress": progress}
            with kept_files.transaction(kept_ref.root, scope="user", durable=True):
                stamp = time.time_ns()
                kept_files.write(path, _fact_text(payload).encode("utf-8"), mtime_ns=stamp, durable=True)
                update_locator(root.parent, root.name, payload, limit=_MAX_FACT_FILES, updated_at_ns=stamp)
        return str(root)

    with locked_json_path(_runtime_fact_fence_path(root.parent)):
        previous = _read_json_dict(path)
        if not previous:
            return ""

        status = str(request.status or "").strip().lower()
        if status not in {"failed", "cancelled"}:
            raise ValueError(f"unsupported runtime fact terminal status: {request.status!r}")

        run_status = dict(previous.get("run_status")) if isinstance(previous.get("run_status"), dict) else {}
        run_status.update(
            {
                "status": status,
                "response_present": False,
                "error": dict(request.error),
            }
        )
        progress = (
            dict(previous.get("runtime_progress"))
            if isinstance(previous.get("runtime_progress"), dict)
            else {}
        )
        progress.update({"phase": status, "updated_at": _utc_timestamp()})
        payload = {**previous, "run_status": run_status, "runtime_progress": progress}
        _write_json_atomic(path, payload)
        update_locator(root.parent, root.name, payload, limit=_MAX_FACT_FILES)
    return str(root)


# LLM: 批准事实沿原字段保留规则，只同步同根locator，不增加批准或完成语义。
# 函数用途: 保存已批准事实并保持定位页与原文件一致。
def write_approved_runtime_fact_source(request: ApprovedRuntimeFactSourceRequest) -> str:
    if not request.fact_id:
        return ""
    root = request.root / "memory_archive" / "runtime_facts" / _safe_id(request.fact_id)
    task_path = root / "task.json"
    kept_ref = kept_files.active_ref(task_path)
    if kept_ref is not None:
        with locked_json_path(task_path):
            previous, existing_bytes, _mtime_ns = _read_existing_kept_fact(task_path)
            payload = _approved_fact_payload(request, previous)
            if existing_bytes is None or previous.get(TURN_PACK_ORIGIN_KEY) == TURN_PACK_ORIGIN:
                payload[TURN_PACK_ORIGIN_KEY] = TURN_PACK_ORIGIN
            with kept_files.transaction(kept_ref.root, scope="user", durable=True):
                stamp = time.time_ns()
                kept_files.write(task_path, _fact_text(payload).encode("utf-8"), mtime_ns=stamp, durable=True)
                update_locator(root.parent, root.name, payload, limit=_MAX_FACT_FILES, updated_at_ns=stamp)
        return str(root)

    with locked_json_path(_runtime_fact_fence_path(root.parent)):
        ensure_private_dir(root)
        previous = _read_json_dict(task_path)
        payload = _approved_fact_payload(request, previous)
        if _turn_pack_origin(task_path, previous):
            payload[TURN_PACK_ORIGIN_KEY] = TURN_PACK_ORIGIN
        _write_json_atomic(task_path, payload)
        update_locator(root.parent, root.name, payload, limit=_MAX_FACT_FILES)
    return str(root)


def _runtime_fact_payload(
    request: RuntimeFactSourceRequest,
    *,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    limit = request.recent_tests_limit
    if limit == 0:
        latest_tests: list[str] = []
    elif request.incremental and isinstance(previous, dict) and previous:
        prev_tests = previous.get("latest_tests") if isinstance(previous.get("latest_tests"), list) else []
        new_tests = _tool_test_items(request.archive_tool_calls)
        merged_tests = dedupe_strings([*[str(item) for item in prev_tests], *new_tests])
        latest_tests = merged_tests[-limit:] if limit is not None and limit > 0 else merged_tests
    else:
        source_calls = (
            request.archive_tool_calls[-limit:]
            if limit is not None and limit > 0
            else request.archive_tool_calls
        )
        latest_tests = dedupe_strings(_tool_test_items(source_calls))
        if limit is not None and limit > 0:
            latest_tests = latest_tests[-limit:]
    desired_outputs = runtime_desired_outputs(request.delivery_contract, request.runtime_injections)
    delivery_contract = _delivery_contract_payload(request.delivery_contract)
    target_coverage = _target_coverage_payload(request.delivery_contract)
    if isinstance(request.cached_run_intent, dict):
        run_intent = dict(request.cached_run_intent)
    elif (
        request.incremental
        and isinstance(previous, dict)
        and isinstance(previous.get("run_intent"), dict)
        and str(previous.get("goal") or "") == request.user_prompt.strip()
    ):
        run_intent = dict(previous["run_intent"])
    else:
        run_intent = build_run_intent(
            user_prompt=request.user_prompt,
            delivery_contract=request.delivery_contract,
            workspace_root=request.root,
        )
        if desired_outputs and not run_intent_has_desired_outputs(run_intent):
            run_intent = run_intent_payload(
                reference_roots=[],
                desired_outputs=[item["target_path"] for item in desired_outputs if item.get("target_path")],
            )
    return {
        "version": 1,
        "source": "runtime_fact_source",
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "goal": request.user_prompt.strip(),
        "next_actions": list(request.next_actions),
        "acceptance": [],
        "constraints": [],
        "latest_tests": latest_tests,
        "desired_outputs": desired_outputs,
        "delivery_contract": delivery_contract,
        "target_coverage": target_coverage,
        "run_intent": run_intent,
        "runtime_progress": _runtime_progress_payload(request, previous=previous),
        "run_status": {
            "status": request.status,
            "backend": request.backend,
            "response_present": bool(request.response_text.strip()),
        },
    }


def _delivery_contract_payload(value: dict[str, Any] | None) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _target_coverage_payload(value: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    coverage = value.get("target_coverage_contract")
    return dict(coverage) if isinstance(coverage, dict) else {}


def _runtime_progress_payload(
    request: RuntimeFactSourceRequest,
    *,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prev_progress = (
        previous.get("runtime_progress")
        if request.incremental and isinstance(previous, dict) and isinstance(previous.get("runtime_progress"), dict)
        else {}
    )
    prev_executed = prev_progress.get("executed_tools") if isinstance(prev_progress.get("executed_tools"), list) else []
    prev_archive_refs = (
        prev_progress.get("latest_archive_refs") if isinstance(prev_progress.get("latest_archive_refs"), list) else []
    )
    prev_artifact_refs = (
        prev_progress.get("artifact_refs") if isinstance(prev_progress.get("artifact_refs"), list) else []
    )
    return {
        "phase": request.phase or _phase_from_status(request.status),
        "source": request.source,
        "tool_rounds": max(0, int(request.tool_rounds or 0)),
        "executed_tools": dedupe_strings(
            [
                *[str(item) for item in prev_executed if str(item).strip()],
                *[str(item) for item in request.executed_tools if str(item).strip()],
            ]
        )[-20:],
        "latest_archive_refs": dedupe_strings(
            [*[str(item) for item in prev_archive_refs if str(item)], *request.latest_archive_refs]
        )[-20:],
        "artifact_refs": dedupe_strings(
            [*[str(item) for item in prev_artifact_refs if str(item)], *request.artifact_refs]
        )[-20:],
        "model_calls": dict(request.model_calls),
        "updated_at": _utc_timestamp(),
    }


def _phase_from_status(status: str) -> str:
    normalized = str(status or "").strip()
    if normalized == "DONE":
        return "final"
    if normalized in {"FAILED", "TIMEOUT", "CHANNEL_ERROR", "CANCELLED", "ABANDONED", "INTERRUPTED"}:
        return normalized.lower()
    return "running"


def _write_json_atomic(path: Path, payload: dict[str, Any], *, durable: bool = True) -> None:
    # LLM: 运行时事实含会话正文，落盘一律走私有原子写（0600/0700）；输出字节与原实现一致（无尾换行）。
    #   durable 默认 True；只有工具循环进度投影显式传 False。
    # 函数用途: 以仅本人可读写的权限原子替换一个 JSON 文件（写文件、可能 chmod 目录）。
    write_private_text_file_atomic(path, _fact_text(payload), durable=durable)


# LLM: 事实文件唯一序列化口径；同字节跳过与真正写入必须共用它，任何一边单独改参数都会让跳过判断失真。
# 函数用途: 把事实载荷序列化为落盘的精确文本（无尾换行）。
def _fact_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def _utc_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _approved_fact_payload(request: ApprovedRuntimeFactSourceRequest, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous if isinstance(previous, dict) else {}
    payload = _preserved_runtime_fields(previous)
    payload.update({
        "version": 1,
        "source": "approved_runtime_fact_source",
        "fact_id": request.fact_id,
        "source_apply_id": request.source_apply_id,
        "goal": request.goal.strip() or str(previous.get("goal") or "").strip(),
        "next_actions": _merged_string_items(previous.get("next_actions"), request.next_actions),
        "acceptance": _merged_string_items(previous.get("acceptance"), request.acceptance),
        "constraints": _merged_string_items(previous.get("constraints"), request.constraints),
        "latest_tests": _merged_string_items(previous.get("latest_tests"), request.latest_tests),
        "run_status": {
            "status": "approved_manual_completion",
            "backend": "manual",
            "response_present": False,
        },
    })
    return payload


def _preserved_runtime_fields(previous: dict[str, Any]) -> dict[str, Any]:
    preserved: dict[str, Any] = {}
    for key in (
        "request_id",
        "run_id",
        "task_id",
        "desired_outputs",
        "delivery_contract",
        "target_coverage",
        "run_intent",
        "runtime_progress",
    ):
        if key in previous:
            preserved[key] = previous[key]
    return preserved


def _merged_string_items(previous: Any, approved: list[str]) -> list[str]:
    return dedupe_strings([*_value_strings(previous), *approved])


def _value_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list | tuple):
        return [item for raw in value for item in _value_strings(raw)]
    return []


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        # 已结算打包的事实再续写时，以打包件原字节为上一版，回写仍落回原路径。
        data = _packed_prior(path)
        if data is None:
            return {}
    except OSError:
        return {}
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


# LLM: 归属只在本版首次建这份事实时记下；之后续写、终态、批准、恢复都沿用原事实的有无（旧版写的永远没有）。
#   原件与打包件都没有才算首次；前件读不清（忙、坏件、读错）不记，宁可留散件。
# 函数用途: 判断这次写出的事实是否带本版归属标记。
def _turn_pack_origin(path: Path, previous: dict[str, Any] | None) -> bool:
    from ..user_space import TurnFileSource

    if not previous:
        try:
            previous = json.loads(TurnFileSource(path).read_bytes().decode("utf-8"))
        except FileNotFoundError:  # absent: neither the turn file nor its packed copy exists, so this is the first write
            return True
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
    return isinstance(previous, dict) and previous.get(TURN_PACK_ORIGIN_KEY) == TURN_PACK_ORIGIN


# LLM: 原件缺失时只有“确实没有打包件”才算空前像；打包件忙或读不了在同一次写里只重试一次，仍读不清就
#   抛出，本次不写原件、不发布猜测的空前像，打包头保持不变（调用方按既有错误处理）。
# 函数用途: 读原件缺失时的打包前像；没有返回 None，仍不明则抛 OSError。
def _packed_prior(path: Path) -> bytes | None:
    from ..user_space import read_packed_turn_file

    try:
        found = read_packed_turn_file(path)
    except OSError:
        found = read_packed_turn_file(path)
    return None if found is None else found.data


def _tool_test_items(tool_calls: list[Any]) -> list[str]:
    return [item for call in tool_calls if (item := _tool_test_item(call))]


def _tool_test_item(call: Any) -> str:
    text = json.dumps(call, ensure_ascii=False, sort_keys=True) if isinstance(call, dict) else str(call)
    if not _looks_like_test_command(text):
        return ""
    return text[:240]


def _looks_like_test_command(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("pytest", "unittest", "ruff check", "npm test", "cargo test"))


def _safe_id(value: str) -> str:
    return safe_id(value, default="run")


__all__ = [
    "ApprovedRuntimeFactSourceRequest",
    "RuntimeFactTerminalRequest",
    "RuntimeFactSourceRequest",
    "update_runtime_fact_terminal",
    "write_approved_runtime_fact_source",
    "write_runtime_fact_source",
]
