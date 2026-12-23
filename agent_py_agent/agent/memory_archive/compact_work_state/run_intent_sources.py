"""Run-intent extraction for compact work-state snapshots."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...common.value_parsing import dedupe_strings
from ...run_intent import run_intent_payload
from ...runtime_errors import DataCorruptionError, runtime_error_report
from ...subagents.services.agent_run_state import read_agent_state_payload


def compact_run_intent_payload(roots: list[Path], *, reader: Callable | None = None) -> dict[str, Any]:
    reference_roots: list[str] = []
    desired_outputs: list[str] = []
    load_errors: list[dict[str, Any]] = []
    for root in roots:
        intent, load_error = _run_intent_from_task_json_report(root / "task.json", reader=reader)
        if load_error:
            load_errors.append(load_error)
        reference_roots.extend(_payload_items(intent.get("reference_roots")))
        desired_outputs.extend(_payload_items(intent.get("desired_outputs")))
    payload = run_intent_payload(reference_roots=dedupe_strings(reference_roots), desired_outputs=dedupe_strings(desired_outputs))
    if load_errors:
        payload["load_errors"] = load_errors
    return payload


def _run_intent_from_task_json_report(path: Path, *, reader: Callable | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from ...user_space import TurnFileSource, kept_files

    kept_present = kept_files.active_ref(path) is not None and kept_files.exists(path)
    if not kept_present and not TurnFileSource(path).exists():
        return {}, None
    if reader is None:
        payload, load_error = _read_task_json_payload_report(path)
    else:
        try:
            payload, load_error = reader(path), None
        except (OSError, ValueError) as exc:
            payload, load_error = {}, _task_json_load_error(exc, path)
    if load_error:
        return {}, load_error
    intent = payload.get("run_intent") if isinstance(payload, dict) else None
    return (intent if isinstance(intent, dict) else {}), None


def _read_task_json_payload_report(path: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from ...user_space import kept_files, read_packed_turn_file

    try:
        if kept_files.active_ref(path) is not None:
            try:
                payload = json.loads(kept_files.read(path).decode("utf-8"))
            except FileNotFoundError:  # absent: not in kept_files, try legacy disk/packed fallback
                payload = None
        else:
            payload = None
        if payload is None:
            try:
                payload = read_agent_state_payload(path)
            except FileNotFoundError:
                # 已结算打包的运行事实：原件缺失时读本户月段原字节；都没有仍报原缺失。
                packed = read_packed_turn_file(path)
                if packed is None:
                    raise
                payload = json.loads(packed.data.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return {}, _task_json_load_error(exc, path)
    if not isinstance(payload, dict):
        return {}, _task_json_load_error(DataCorruptionError(f"task.json root must be a JSON object: {path}"), path)
    return payload, None


def _task_json_load_error(exc: BaseException, path: Path) -> dict[str, Any]:
    report = runtime_error_report(exc, context="compact_work_state.run_intent.task_json")
    report["path"] = str(path)
    return report


def _payload_items(value: Any) -> list[str]:
    payload = value if isinstance(value, dict) else {}
    items = payload.get("items")
    if not isinstance(items, list | tuple):
        return []
    return [text for item in items if (text := str(item).strip())]


__all__ = ["compact_run_intent_payload"]
