"""在应用原有查找位置扩增历史日志和结构化记录。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .remap import Remap, identity
from .snapshot import (
    MAX_TREE_ENTRIES,
    ScanBudget,
    bounded_names,
    clone_regular,
    eligible_tree_name,
    open_dir,
)
from .transcripts import scale_segmented_transcript


def _write_json(target: Path, document):
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as out:
        json.dump(document, out, ensure_ascii=False, separators=(",", ":"))
        out.write("\n")


def _schedule_store(source: Path, target: Path, scale: int, remap: Remap):
    from agent_py_agent.agent.scheduler.repository import _TERMINAL_RUN_STATUSES

    original = json.loads(source.read_bytes())
    combined = remap.document(original, 0)
    terminal_rows = {}
    edges = 0
    combined["jobs"], combined["runs"] = {}, {}
    for replica in range(scale):
        for key, value in original.get("jobs", {}).items():
            row = remap.document(value, replica)
            if value.get("status") not in {"deleted", "cancelled", "completed"}:
                row.update(status="paused", next_run_at=0, paused_reason="isolated_fixture")
            row["cancel_pending_run_ids"] = []
            if row.get("alias"):
                row["alias"] = identity(row["alias"], replica)
            paired_key = identity(key, replica)
            if paired_key in combined["jobs"] or row.get("job_id") != paired_key:
                raise ValueError("scheduler store job 身份冲突或内外键不一致")
            combined["jobs"][paired_key] = row
        for key, value in original.get("runs", {}).items():
            row = remap.document(value, replica)
            status = row.get("status")
            row.update(status=status if status in _TERMINAL_RUN_STATUSES else "cancelled",
                       dispatch_admitted=False, runner_pid=0, claim_expires_at=0)
            paired_key = identity(key, replica)
            if paired_key in terminal_rows or row.get("run_id") != paired_key:
                raise ValueError("scheduler store run 身份冲突或内外键不一致")
            terminal_rows[paired_key] = row
            edges += row.get("job_id") in combined["jobs"]
    old_edges = sum(run.get("job_id") in original["jobs"] for run in original["runs"].values())
    if edges != old_edges * scale:
        raise ValueError("scheduler store 的 run→job 关系未按原始匹配率扩容")
    _write_json(target, combined)
    return {"jobs": len(combined["jobs"]), "runs": 0, "historical_run_job_edges": edges}, terminal_rows


def _receipt_ref(target: Path, row: dict) -> int:
    request = row.get("request_id")
    turn = row.get("target_turn_id")
    if not isinstance(request, str) or not request:
        return 0
    if target.stem != request:
        raise ValueError("input receipt 文件名与 request_id 不一致")
    if not isinstance(turn, str) or not turn:
        return 0
    turn_key = hashlib.sha256(turn.encode()).hexdigest()
    request_key = hashlib.sha256(request.encode()).hexdigest()
    _write_json(target.parent / "by_turn" / turn_key / f"{request_key}.json", {
        "schema_version": "gateway_input_turn_ref.v1",
        "request_id": request,
        "target_turn_id": turn,
        "client_message_id": row.get("client_message_id", ""),
    })
    return 1


def _receipt(row: dict):
    if row.get("schema_version") == "gateway_input_receipt.v1" and row.get("disposition") in {"pending", "queued"}:
        row["disposition"] = "active_turn"
    if row.get("state") in {"pending", "active_pending", "queued"}:
        row["state"] = "terminal_unknown"
    request = row.get("prepared_request")
    if isinstance(request, dict) and request:
        # 回执重写后仍按网关合同计算稳定载荷摘要。
        keys = (
            "id", "request_id", "kind", "goal", "metadata", "source", "user_id", "conversation", "system_task",
            "inject", "prompt_files", "input_media", "save", "include_prompt", "resume_context", "client_capabilities",
        )
        payload = {key: request[key] for key in keys if key in request}
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        row["prepared_payload_digest"] = hashlib.sha256(data.encode()).hexdigest()
    return row


def _omit_compact_authority(row: dict):
    if not row.get("compact_checkpoint_id") and not row.get("compact_generation"):
        return
    for key in tuple(row):
        if key.startswith(("compact_", "compacted_")) or key == "summary":
            row.pop(key)
    metadata = row.get("metadata")
    if isinstance(metadata, dict):
        metadata.pop("compact_commit_boundary", None)


def _scale_json(source: Path, target: Path, family: str, replica: int, remap: Remap, *, portable: bool):
    try:
        original = json.loads(source.read_bytes())
    except (UnicodeError, ValueError):
        if family in {"input_receipts", "responses"}:
            raise ValueError(f"网关 {family} 有无效 JSON，无法构造可查找历史") from None
        with open_dir(source.parent) as fd:
            clone_regular(fd, source.name, target, portable=portable)
        return 0, None
    value = remap.document(original, replica, historical=family in {"conversations", "tasks", "runs"})
    if family == "conversations" and source.parent.name == "threads" and isinstance(value, dict):
        _omit_compact_authority(value)
    if family == "input_receipts" and isinstance(value, dict):
        _receipt(value)
    if family == "responses" and isinstance(value, dict):
        request_id = value.get("request_id") or value.get("id")
        if isinstance(request_id, str) and request_id != target.stem:
            raise ValueError("response 文件名与 request_id 不一致")
    _write_json(target, value)
    is_receipt = family == "input_receipts" and isinstance(value, dict)
    derived_refs = _receipt_ref(target, value) if is_receipt else 0
    return derived_refs, value


def _scale_jsonl(
    source: Path, target: Path, replicas, remap: Remap, *, historical: bool, canonical_fields=(), terminal_rows=None,
):
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    preserved_bad = 0
    canonical = 0
    from agent_py_agent.agent.scheduler.repository import _TERMINAL_RUN_STATUSES

    with target.open("xb") as output:
        for replica in replicas:
            with source.open("rb") as input_file:
                for line in input_file:
                    try:
                        row = json.loads(line)
                    except (UnicodeError, ValueError):
                        encoded = line.rstrip(b"\r\n")
                        preserved_bad += 1
                    else:
                        if canonical_fields and _record_has_fields(row, canonical_fields):
                            canonical += 1
                        was_terminal = (
                            terminal_rows and isinstance(row, dict) and row.get("status") in _TERMINAL_RUN_STATUSES
                        )
                        row = remap.document(row, replica, historical=historical)
                        if was_terminal and isinstance(row.get("run_id"), str):
                            candidate = terminal_rows.get(row["run_id"])
                            if candidate is not None and row.get("job_id") != candidate.get("job_id"):
                                raise ValueError("SCHEDULER_HISTORY_RUN_CONFLICT：同一运行身份指向不同任务")
                            terminal_rows.pop(row["run_id"], None)
                        encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
                    output.write(encoded + b"\n")
                    rows += 1
    return rows, preserved_bad, canonical


def _record_has_fields(row, fields):
    return isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key].strip() for key in fields)


def _canonical_line_fields(family: str, parts: tuple[str, ...]):
    if family == "conversations" and len(parts) == 2 and parts[0] == "messages":
        return ("thread_id", "message_id", "role")
    if family == "scheduler" and (parts == ("history.jsonl",) or parts[0] == "archive"):
        return ("job_id", "run_id")
    if family == "events-daily":
        return ("event_id", "event_type")
    return ()


def _canonical_json(family: str, parts: tuple[str, ...], row) -> bool:
    if family in {"input_receipts", "responses"} and len(parts) == 1:
        if family == "input_receipts":
            return _record_has_fields(row, ("request_id", "schema_version", "client_input_digest"))
        return _record_has_fields(row, ("request_id", "status")) or _record_has_fields(row, ("id", "status"))
    if family in {"tasks", "runs"} and parts[-2:] == ("work", "state.json"):
        return _record_has_fields(row, ("task_id", "status"))
    return False


def tree_size(base: Path, *, max_entries=MAX_TREE_ENTRIES):
    counts = {"files": 0, "logical_bytes": 0, "reported_blocks_bytes": 0}
    budget = ScanBudget(max_entries)

    def measure(directory: Path):
        for name in bounded_names(directory, budget):
            path = directory / name
            if path.is_symlink():
                raise ValueError("结果目录中存在符号链接")
            if path.is_dir():
                measure(path)
                continue
            if not path.is_file():
                raise ValueError("结果存在非常规文件")
            info = path.stat()
            if info.st_nlink != 1:
                raise ValueError("结果存在硬链接")
            counts["files"] += 1
            counts["logical_bytes"] += info.st_size
            counts["reported_blocks_bytes"] += info.st_blocks * 512

    if base.exists():
        measure(base)
    return counts


def scale_tree(base: Path, target: Path, family: str, scale: int, remap: Remap, *, portable: bool, event_identity=""):
    from .event_segments import finalize_segment

    target.mkdir(parents=True, exist_ok=True)
    fields = {"jsonl_rows": 0, "preserved_invalid_jsonl_rows": 0, "derived_receipt_refs": 0}
    fields["canonical_records"] = 0
    event_proofs = {"verified": 0, "quarantined": 0}
    proof_files = 0
    fields["segmented_transcripts"] = 0
    fields["cold_transcript_rows"] = 0
    fields["cold_transcript_segments"] = 0
    generated_transcript_files = 0
    produced_files = 0
    terminal_rows = None
    initial_terminal_rows = 0
    if family == "scheduler" and (base / "store.json").is_file():
        fields["scheduler_store"], terminal_rows = _schedule_store(
            base / "store.json", target / "store.json", scale, remap,
        )
        initial_terminal_rows = len(terminal_rows)
        produced_files += 1
    budget = MAX_TREE_ENTRIES
    for current, dirs, names in os.walk(base):
        budget -= len(dirs) + len(names)
        if budget < 0:
            raise ValueError("FIXTURE_SCAN_BUDGET_EXCEEDED：会话历史处理达到文件系统条目限额")
        folder = Path(current)
        if family == "files":
            from agent_py_agent.agent.common.sharded_dir_routing import (
                ROUTING_MANIFEST_NAME,
                read_routing_state,
            )

            dirs[:] = [name for name in dirs if eligible_tree_name(name, family, preserve_state=False,
                                                                  at_family_root=folder == base)]
            names = [name for name in names if eligible_tree_name(name, family, preserve_state=False,
                                                                  at_family_root=folder == base)]
            if ROUTING_MANIFEST_NAME in names:
                names.remove(ROUTING_MANIFEST_NAME)
                routing = read_routing_state(folder)
                has_legacy_bodies = any(name.endswith(".txt") for name in names)
                if routing is not None and not (routing["legacy_flat_empty"] and has_legacy_bodies):
                    with open_dir(folder) as fd:
                        clone_regular(fd, ROUTING_MANIFEST_NAME, target / ROUTING_MANIFEST_NAME, portable=portable)
                    produced_files += 1
        if family == "conversations" and folder == base / "messages":
            if "archive" in dirs:
                dirs.remove("archive")
            manifests = {entry for entry in names if entry.endswith(".manifest.json")}
            for filename in sorted(manifests):
                hot = folder / (filename.removesuffix(".manifest.json") + ".jsonl")
                if not hot.is_file():
                    raise ValueError("会话冷热清单缺失活动文件")
                for replica in range(scale):
                    output = target / "messages" / remap.file_name(hot.name, replica)
                    result = scale_segmented_transcript(hot, output, replica, remap)
                    if result is None:
                        # 未提交的 prepared 轮转由旧活动文件完整代表。
                        rows, bad, canonical = _scale_jsonl(
                            hot, output, (replica,), remap, historical=True,
                            canonical_fields=_canonical_line_fields(family, ("messages", hot.name)),
                        )
                        fields["jsonl_rows"] += rows
                        fields["preserved_invalid_jsonl_rows"] += bad
                        fields["canonical_records"] += canonical
                    else:
                        fields["segmented_transcripts"] += 1
                        fields["cold_transcript_rows"] += result["cold_rows"]
                        fields["cold_transcript_segments"] += result["segments"]
                        fields["jsonl_rows"] += result["cold_rows"] + result["hot_rows"]
                        fields["canonical_records"] += result["cold_rows"] + result["hot_rows"]
                        generated_transcript_files += 1 + tree_size(output.parent / "archive" / output.stem)["files"]
                    produced_files += 1
            names = [name for name in names if name not in manifests
                     and (not name.endswith(".jsonl") or name.removesuffix(".jsonl") + ".manifest.json" not in manifests)]
        for name in sorted(names):
            source = folder / name
            parts = source.relative_to(base).parts
            if family == "scheduler" and parts in {("store.json",), ("store.preimage.json",)}:
                if name == "store.preimage.json":
                    fields["scheduler_preimage"], _ = _schedule_store(source, target / name, scale, remap)
                    produced_files += 1
                continue
            same_series = (family in {"events-daily", "event-log"}
                           or family == "scheduler" and parts == ("history.jsonl",))
            shared = family == "tool-blobs" or (
                family == "conversations" and parts in {("channel_bindings.json",), ("user_latest_threads.json",)}
            )
            series = [(parts, range(scale))] if same_series else [(parts, (0,))] if shared else [
                (remap.file_parts(family, parts, replica), (replica,)) for replica in range(scale)
            ]
            for target_parts, replicas in series:
                output = target.joinpath(*target_parts)
                if family == "tool-blobs":
                    with open_dir(source.parent) as fd:
                        clone_regular(fd, name, output, portable=portable)
                elif name.endswith(".jsonl"):
                    rows, bad, canonical = _scale_jsonl(
                        source, output, replicas, remap,
                        historical=family in {"scheduler", "conversations", "tasks", "runs"},
                        canonical_fields=_canonical_line_fields(family, parts),
                        terminal_rows=terminal_rows,
                    )
                    fields["jsonl_rows"] += rows
                    fields["preserved_invalid_jsonl_rows"] += bad
                    if family == "events-daily":
                        state, sidecar_written = finalize_segment(target, output, event_identity)
                        event_proofs[state] += 1
                        proof_files += sidecar_written
                        if state == "verified":
                            fields["canonical_records"] += canonical
                    else:
                        fields["canonical_records"] += canonical
                elif name.endswith(".json"):
                    refs, row = _scale_json(
                        source, output, family, replicas[0], remap, portable=portable,
                    )
                    fields["derived_receipt_refs"] += refs
                    fields["canonical_records"] += _canonical_json(family, parts, row)
                else:
                    with open_dir(source.parent) as fd:
                        clone_regular(fd, name, output, portable=portable)
                produced_files += 1
    if terminal_rows is not None:
        fields["scheduler_store"]["historical_runs_added"] = len(terminal_rows)
        fields["scheduler_store"]["historical_runs_already_present"] = initial_terminal_rows - len(terminal_rows)
        if terminal_rows:
            history = target / "history.jsonl"
            produced_files += int(not history.exists())
            with history.open("ab") as handle:
                for row in terminal_rows.values():
                    handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
            fields["jsonl_rows"] += len(terminal_rows)
    metrics = tree_size(target)
    if family == "events-daily":
        fields["event_segment_proofs"] = event_proofs
    if metrics["files"] != produced_files + fields["derived_receipt_refs"] + generated_transcript_files + proof_files:
        raise ValueError(f"{family} 输出文件数与计划不一致")
    return metrics | fields
