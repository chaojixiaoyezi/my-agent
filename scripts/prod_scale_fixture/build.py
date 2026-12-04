"""生产数据压测夹具的入口合同。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .databases import checkpoint, scale_database
from .files import _scale_jsonl, scale_tree, tree_size
from .remap import Remap
from .snapshot import (
    MAX_TREE_ENTRIES,
    PROTECTED_FAMILIES,
    ScanBudget,
    absolute_path,
    bounded_names,
    clone_database,
    clone_regular,
    clone_tree,
    open_dir,
)
from .transcripts import verify_captured_compact

REQUIRED_FAMILIES = {
    "runtime.db", "local.db", "conversations", "scheduler", "input_receipts", "responses",
    "tasks", "runs", "events-daily",
}
_GLOB_FAMILIES = {
    "runtime.db": ("runtime.db", "data/runtime.db"),
    "local.db": ("local_store/local.db", "data/local_store/local.db", "data/local_store.sqlite3"),
    "conversations": ("conversations", "data/conversations"),
    "scheduler": ("data/scheduler",),
    "input_receipts": ("input_receipts", "workspace/runtime/services/gateway/input_receipts"),
    "responses": ("responses", "workspace/runtime/services/gateway/responses"),
    "events-daily": ("events-daily", "local_store/events-daily", "data/local_store/events-daily", "data/events-daily"),
    "event-log": ("local_store/events.jsonl", "data/local_store/events.jsonl", "data/events.jsonl"),
    "files": ("local_store/files", "data/local_store/files", "data/files"),
    "compact": ("compact",),
    "memory": ("memory",),
    "memory_archive": ("memory_archive",),
    "memory.md": ("memory.md",),
    "tool-blobs": ("data/tool_operation_results",),
    "tasks": ("tasks",),
    "runs": ("runs",),
}
_DB_FAMILIES = {"runtime.db", "local.db"}
_SINGLE_FILE_FAMILIES = _DB_FAMILIES | {"event-log", "memory.md"}


@dataclass(frozen=True)
class Family:
    name: str
    path: Path
    owner: str


def _directory(path: Path) -> bool:
    try:
        with open_dir(path):
            return True
    except FileNotFoundError:
        return False


def _owner_roots(source: Path):
    roots = [source]
    budget = ScanBudget(MAX_TREE_ENTRIES)
    if _directory(source / "owners"):
        for relative in ("owners/local", "owners/providers/*/users", "owners/providers/*/groups"):
            for parent in source.glob(relative):
                if not _directory(parent):
                    continue
                with open_dir(parent) as directory:
                    for name in sorted(bounded_names(directory, budget)):
                        if name.startswith("."):
                            continue
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            roots.append(parent / name)
    return roots


def discover(source: Path, owners=None):
    owners = _owner_roots(source) if owners is None else owners
    roots = [(owner, owner) for owner in owners]
    budget = ScanBudget(MAX_TREE_ENTRIES)
    for owner in owners:
        workspaces = owner / "workspace/runtime/workspaces"
        if _directory(workspaces):
            with open_dir(workspaces) as directory:
                for name in sorted(bounded_names(directory, budget)):
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if not name.startswith(".") and stat.S_ISDIR(info.st_mode):
                        roots.append((workspaces / name, owner))
    for root, owner in roots:
        for family, topology in _GLOB_FAMILIES.items():
            if root != owner and family in PROTECTED_FAMILIES:
                continue
            for location in topology:
                path = root / location
                try:
                    with open_dir(path.parent) as parent:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                expected = stat.S_ISREG if family in _SINGLE_FILE_FAMILIES else stat.S_ISDIR
                if not expected(info.st_mode):
                    raise ValueError(f"数据族 {family} 的指定路径类型异常 {path.relative_to(source)}")
                if family in _DB_FAMILIES and not info.st_size:
                    # 历史空占位文件没有 SQLite 权威记录。
                    continue
                yield Family(family, path.relative_to(source), str(owner.relative_to(source)))


def _capture(source: Path, base: Path, families, *, portable: bool, preserve_state: bool, budget: ScanBudget, log):
    evidence = {}
    for entry in families:
        initial = source / entry.path
        captured = base / entry.path
        log(f"捕获 {entry.name} {entry.path}")
        if entry.name in _DB_FAMILIES:
            method = clone_database(initial, captured, portable=portable)
            checkpoint(captured)
            details = {"method": method, "logical_bytes": captured.stat().st_size, "files": 1}
        elif entry.name in {"event-log", "memory.md"}:
            with open_dir(initial.parent) as parent:
                method = clone_regular(parent, initial.name, captured, portable=portable)
            details = {"method": method, "logical_bytes": captured.stat().st_size, "files": 1}
        else:
            methods = clone_tree(
                initial, captured, entry.name, portable=portable, preserve_state=preserve_state, budget=budget,
            )
            details = tree_size(captured) | {"capture": methods}
        evidence[str(entry.path)] = details
    return evidence


def _required_space(base: Path, families, capture: dict, scale: int, *, portable: bool) -> int:
    # COW 会共享原始不可变产物。SQLite 新页和改写后的结构化记录需要真实可用空间。
    output_bound = 0
    for entry in families:
        if entry.name in PROTECTED_FAMILIES:
            continue
        logical = capture[str(entry.path)]["logical_bytes"]
        if portable or entry.name in _DB_FAMILIES | {"event-log"}:
            output_bound += logical * (scale + int(entry.name in _DB_FAMILIES))
            continue
        for current, _, files in os.walk(base / entry.path):
            for filename in files:
                if filename.endswith((".json", ".jsonl")):
                    output_bound += (Path(current) / filename).stat().st_size * scale
    return output_bound + max(output_bound // 10, 16 * 1024 ** 2)


def _validate_destination(source: Path, destination: Path):
    live = absolute_path(Path.home() / ".my-agent")
    if (destination.is_relative_to(live) or source.is_relative_to(destination)
            or destination.is_relative_to(source)):
        raise ValueError("目标需是与源目录及活 .my-agent 不相交的独立路径")
    with open_dir(source) as source_fd, open_dir(destination.parent) as target_fd:
        source_info = os.fstat(source_fd)
        parent_info = os.fstat(target_fd)
    forbidden = {(source_info.st_dev, source_info.st_ino)}
    try:
        live_info = live.stat()
    except FileNotFoundError:
        pass
    else:
        forbidden.add((live_info.st_dev, live_info.st_ino))
    for location in (destination.parent, *destination.parent.parents):
        info = location.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino) in forbidden:
            raise ValueError("实际文件系统目标不能位于源目录或活 .my-agent 内")
    if parent_info.st_uid != os.getuid() and not (parent_info.st_mode & stat.S_ISVTX):
        raise ValueError("目标父目录需由当前用户持有或使用带 sticky bit 的临时目录")
    if os.path.lexists(destination):
        raise FileExistsError(f"目标已存在 {destination}，请选择全新目录")


def _owner_key(name: str) -> str:
    path = Path(name)
    parts = path.parts
    if name == "." or (not path.is_absolute() and ".." not in parts and (
        len(parts) == 3 and parts[:2] == ("owners", "local")
        or len(parts) == 5 and parts[:2] == ("owners", "providers") and parts[3] in {"users", "groups"}
    )):
        return str(path)
    raise ValueError(f"无效 owner 路径 {name}，传入源目录下的 owner 相对路径或 .")


def _event_identity(output: Path, events_path: Path) -> str:
    from agent_py_agent.agent.local_storage.events import read_events_db_identity

    directory = output / events_path.parent
    candidates = [file for file in (directory / "local.db", directory / "local_store.sqlite3") if file.is_file()]
    if len(candidates) != 1:
        return ""
    store = candidates[0]
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='metadata'").fetchone() is None:
            return ""
        return read_events_db_identity(conn)


def _check_blobs(root: Path, db: Path):
    result = {"verified": 0, "missing_or_invalid": 0}
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='tool_operation_result_blobs'",
        ).fetchone() is None:
            return result
        for ref, size in conn.execute("SELECT DISTINCT blob_ref, bytes FROM tool_operation_result_blobs"):
            scheme, colon, digest = str(ref).partition(":")
            if scheme != "sha256" or not colon or len(digest) != 64 or set(digest) - set("0123456789abcdef"):
                result["missing_or_invalid"] += 1
                continue
            file = root / "data/tool_operation_results" / digest[:2] / (digest + ".json")
            if not file.is_file() or file.stat().st_size != size:
                result["missing_or_invalid"] += 1
                continue
            with file.open("rb") as handle:
                matches = hashlib.file_digest(handle, "sha256").hexdigest() == digest
            result["verified" if matches else "missing_or_invalid"] += 1
    return result


def _canonical_count(family: str, detail: dict) -> int:
    if family == "runtime.db":
        return detail["rows"].get("tool_operations", 0)
    if family == "local.db":
        rows = detail["rows"]
        return rows.get("records", 0) if rows.get("records_fts", 0) else 0
    records = detail.get("canonical_records", 0)
    if family == "scheduler" and not detail.get("scheduler_store", {}).get("jobs", 0):
        return 0
    return records


def _verify_protected(base: Path, families, capture: dict, scopes, max_entries: int):
    results = {}
    budget = ScanBudget(max_entries)
    for owner in sorted(scopes):
        selected = [entry for entry in families if entry.owner == owner]
        owner_path = base / owner
        compact = verify_captured_compact(
            owner_path / "compact", (base / entry.path for entry in selected if entry.name == "conversations"), budget,
        )
        authority = {"compact": compact}
        for family in sorted(PROTECTED_FAMILIES - {"compact"}):
            entry = next((match for match in selected if match.name == family), None)
            details = capture.get(str(entry.path)) if entry is not None else None
            if details is None:
                authority[family] = {"state": "absent_from_capture"}
            else:
                excluded = details.get("capture", {}).get("excluded_links_or_special", 0)
                authority[family] = {
                    "state": "partial_excluded_links_or_special" if excluded else "preserved_snapshot",
                    "files": details["files"], "logical_bytes": details["logical_bytes"], "excluded": excluded,
                }
        results[owner] = authority
    return results


def build(
    source: Path, destination: Path, scale: int, *, portable: bool, allow_partial: bool,
    owners=(), required_owners=(), sanitized_execution=False, max_tree_entries=MAX_TREE_ENTRIES, log=print,
):
    if scale not in {1, 2, 5, 10}:
        raise ValueError("放大倍数应为 1、2、5 或 10")
    if not 1 <= max_tree_entries <= MAX_TREE_ENTRIES:
        raise ValueError(f"条目限额应介于 1 与 {MAX_TREE_ENTRIES}")
    preserve_state = scale == 1 and not sanitized_execution
    source, destination = absolute_path(source), absolute_path(destination)
    _validate_destination(source, destination)
    required = {_owner_key(name) for name in required_owners}
    if owners:
        selected = {_owner_key(name) for name in owners}
        available_owners = {
            name: source / name for name in selected if _directory(source / name)
        }
    else:
        available_owners = {str(path.relative_to(source)): path for path in _owner_roots(source)}
        selected = set(available_owners)
    if required - selected and owners:
        raise ValueError("要求验证的 owner 必须包含在 --owner 中")
    unavailable = (selected | required) - available_owners.keys()
    if unavailable and not allow_partial:
        raise ValueError("源快照不存在 owner " + ", ".join(sorted(unavailable)))
    families = sorted(
        (entry for entry in discover(source, [available_owners[name] for name in sorted(selected & available_owners.keys())])
         if preserve_state or entry.name not in PROTECTED_FAMILIES - {"compact"}),
        key=lambda entry: (entry.name == "events-daily", entry.name, entry.path),
    )
    if not families:
        raise ValueError("源路径没有可识别的生产数据族")
    scopes = {entry.owner for entry in families} | required
    if owners:
        scopes |= selected
    counts_by_owner = {owner: Counter() for owner in scopes}
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".prod-scale-") as staging:
        stage = Path(staging)
        base, output = stage / "capture", stage / "output"
        base.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        initial_free = shutil.disk_usage(stage).free
        budget = ScanBudget(max_tree_entries)
        capture = _capture(
            source, base, families, portable=portable, preserve_state=preserve_state, budget=budget, log=log,
        )
        protected = _verify_protected(base, families, capture, scopes, max_tree_entries)

        if preserve_state:
            for entry in families:
                if entry.name in _DB_FAMILIES:
                    db = base / entry.path
                    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                            raise ValueError(f"原始 1× 隔离 SQLite 快照 quick_check 失败 {entry.path}")
            manifest = {
                "schema": "prod_scale_fixture.v2",
                "scale": scale,
                "source": str(source),
                "capture": capture,
                "output": tree_size(base, max_entries=max_tree_entries),
                "protected_authority": protected,
                "selected_owner_paths": sorted(scopes),
                "overall_source_coverage": "incomplete",
                "overall_source_coverage_blockers": ["snapshot_only_without_canonical_expansion_validation"],
                "execution_safe": False,
                "acceptance": "preserved_source_snapshot_only",
            }
            _publish(base, destination, manifest)
            return manifest
        available = shutil.disk_usage(stage).free
        required_space = _required_space(base, families, capture, scale, portable=portable)
        if available < required_space:
            raise ValueError(f"预计至少需要 {required_space} 字节，可用 {available}；选择更大的隔离卷")
        available_inodes = os.statvfs(stage).f_favail
        estimated_files = scale * sum(
            capture[str(entry.path)]["files"] for entry in families if entry.name not in PROTECTED_FAMILIES
        )
        if estimated_files > max_tree_entries:
            raise ValueError(f"FIXTURE_SCAN_BUDGET_EXCEEDED：扩容预估 {estimated_files} 文件，条目限额 {max_tree_entries}")
        if available_inodes > 0 and estimated_files > available_inodes:
            raise ValueError(f"预估需要 {estimated_files} 个文件 inode，可用 {available_inodes}；选择更大的隔离卷")
        remap = Remap(source, destination)
        expansion = {}
        count_by_family: Counter = Counter()
        for entry in families:
            if entry.name in PROTECTED_FAMILIES:
                continue
            log(f"放大 {entry.name} {entry.path}")
            original, result = base / entry.path, output / entry.path
            if not original.exists():
                continue
            if entry.name in _DB_FAMILIES:
                clone_database(original, result, portable=portable)
                detail = scale_database(result, original, scale, remap)
                dest_size = result.stat()
                detail |= {"files": 1, "logical_bytes": dest_size.st_size,
                           "reported_blocks_bytes": dest_size.st_blocks * 512}
            elif entry.name == "event-log":
                lines, bad, _ = _scale_jsonl(original, result, range(scale), remap, historical=False)
                dest_size = result.stat()
                detail = {"files": 1, "jsonl_rows": lines, "logical_bytes": dest_size.st_size,
                          "preserved_invalid_jsonl_rows": bad, "reported_blocks_bytes": dest_size.st_blocks * 512}
            else:
                event_identity = _event_identity(output, entry.path) if entry.name == "events-daily" else ""
                detail = scale_tree(
                    original, result, entry.name, scale, remap, portable=portable, event_identity=event_identity,
                )
            canonical = _canonical_count(entry.name, detail)
            counts_by_owner[entry.owner][entry.name] += canonical
            count_by_family[entry.name] += canonical
            expansion[str(entry.path)] = {"family": entry.name, "owner": entry.owner} | detail
        for entry in families:
            db = output / entry.path
            if entry.name == "runtime.db" and db.is_file():
                expansion[str(entry.path)]["blob_refs"] = _check_blobs(db.parent, db)
        integrity_blockers: dict[str, set[str]] = {owner: set() for owner in counts_by_owner}
        for detail in expansion.values():
            owner = detail["owner"]
            if detail.get("blob_refs", {}).get("missing_or_invalid"):
                integrity_blockers[owner].add("unverified_tool_blob_references")
            if detail.get("event_segment_proofs", {}).get("quarantined"):
                integrity_blockers[owner].add("quarantined_event_segments")
        owner_coverage = {
            owner: {
                "canonical_records": dict(counts),
                "missing_families": sorted(REQUIRED_FAMILIES - {name for name, count in counts.items() if count}),
                "compact_checkpoint_coverage": protected[owner]["compact"] | {
                    "replica_authority": "blocked_mutated_transcripts_cannot_reuse_immutable_compact_proofs",
                    "included_in_execution_fixture": False,
                },
                "integrity_blockers": sorted(integrity_blockers[owner]),
            }
            for owner, counts in sorted(counts_by_owner.items())
        }
        missing = {family for report in owner_coverage.values() for family in report["missing_families"]}
        if missing and not allow_partial:
            detail = " | ".join(
                f"{owner}={','.join(report['missing_families'])}"
                for owner, report in owner_coverage.items() if report["missing_families"]
            )
            raise ValueError(f"owner 缺失可验证的生产记录 {detail}")
        proven = {
            owner for owner, report in owner_coverage.items()
            if not report["missing_families"] and not report["integrity_blockers"]
        }
        dual_owner_source_coverage = (
            "owners/local/main" in proven
            and any(Path(owner).parts[:3] == ("owners", "providers", "feishu") for owner in proven)
        )
        metrics = tree_size(output, max_entries=max_tree_entries)
        blockers = {"mutated_compact_checkpoint_lineage_not_verified"}
        if any(proof["compact"]["failed_heads"] or proof["compact"]["read_failures_by_type"] for proof in protected.values()):
            blockers.add("original_compact_source_head_verification_incomplete")
        if not dual_owner_source_coverage:
            blockers.add("local_and_feishu_source_owner_coverage_not_verified")
        blockers.update(reason for reasons in integrity_blockers.values() for reason in reasons)
        manifest = {
            "schema": "prod_scale_fixture.v2",
            "scale": scale,
            "source": str(source),
            "missing_families": sorted(missing),
            "capture": capture,
            "expansion": expansion,
            "families": dict(count_by_family),
            "owner_coverage": owner_coverage,
            "protected_authority": protected,
            "selected_owner_paths": sorted(selected - ({"."} if "." not in scopes else set())),
            "required_owner_paths": sorted(required),
            "dual_owner_source_coverage": dual_owner_source_coverage,
            "overall_source_coverage": "incomplete",
            "overall_source_coverage_blockers": sorted(blockers),
            "output": metrics,
            "filesystem_free_bytes_before_capture": initial_free,
            "filesystem_free_bytes_before_expansion": available,
            "filesystem_free_bytes_before_publish": shutil.disk_usage(stage).free,
            "estimated_writes_bytes": required_space,
            "estimated_files": estimated_files,
            "filesystem_available_inodes_before_expansion": available_inodes,
            "contains_private_production_history": True,
            "execution_safe": True,
            "acceptance": "fixture_only",
        }
        _publish(output, destination, manifest)
    return manifest


def _publish(output: Path, destination: Path, manifest: dict):
    if os.path.lexists(destination):
        raise FileExistsError(f"目标已出现，发布取消 {destination}")
    with (output / "prod-scale-manifest.json").open("x", encoding="utf-8") as report:
        json.dump(manifest, report, ensure_ascii=False, indent=2, sort_keys=True)
        report.write("\n")
    os.rename(output, destination)
