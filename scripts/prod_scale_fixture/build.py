"""生产数据压测夹具的入口合同。"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .databases import checkpoint, scale_database
from .files import _scale_jsonl, scale_tree, tree_size
from .remap import Remap
from .snapshot import absolute_path, clone_database, clone_regular, clone_tree, open_dir

REQUIRED_FAMILIES = {
    "runtime.db", "local.db", "conversations", "scheduler", "input_receipts", "responses",
    "tasks", "runs", "events-daily",
}
_GLOB_FAMILIES = {
    "runtime.db": ("runtime.db",),
    "local.db": ("local_store/local.db", "data/local_store/local.db", "data/local_store.sqlite3"),
    "conversations": ("conversations", "data/conversations"),
    "scheduler": ("data/scheduler",),
    "input_receipts": ("input_receipts", "workspace/runtime/services/gateway/input_receipts"),
    "responses": ("responses", "workspace/runtime/services/gateway/responses"),
    "events-daily": ("events-daily", "local_store/events-daily", "data/local_store/events-daily"),
    "event-log": ("local_store/events.jsonl", "data/local_store/events.jsonl"),
    "files": ("local_store/files", "data/local_store/files"),
    "tool-blobs": ("data/tool_operation_results",),
    "tasks": ("tasks",),
    "runs": ("runs",),
}
_DB_FAMILIES = {"runtime.db", "local.db"}


@dataclass(frozen=True)
class Family:
    name: str
    path: Path


def _directory(path: Path) -> bool:
    try:
        with open_dir(path):
            return True
    except FileNotFoundError:
        return False


def discover(source: Path):
    roots = [source]
    if _directory(source / "owners"):
        for relative in ("owners/local", "owners/providers/*/users", "owners/providers/*/groups"):
            for parent in source.glob(relative):
                if not _directory(parent):
                    continue
                with open_dir(parent) as directory:
                    for name in sorted(os.listdir(directory)):
                        if name.startswith("."):
                            continue
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            roots.append(parent / name)
    for owner in tuple(roots):
        workspaces = owner / "workspace/runtime/workspaces"
        if _directory(workspaces):
            with open_dir(workspaces) as directory:
                for name in sorted(os.listdir(directory)):
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if not name.startswith(".") and stat.S_ISDIR(info.st_mode):
                        roots.append(workspaces / name)
    for root in roots:
        for family, topology in _GLOB_FAMILIES.items():
            for location in topology:
                path = root / location
                try:
                    with open_dir(path.parent) as parent:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                expected = stat.S_ISREG if family in _DB_FAMILIES | {"event-log"} else stat.S_ISDIR
                if not expected(info.st_mode):
                    raise ValueError(f"数据族 {family} 的指定路径类型异常 {path.relative_to(source)}")
                yield Family(family, path.relative_to(source))


def _capture(source: Path, base: Path, families, *, portable: bool, log):
    evidence = {}
    for entry in families:
        initial = source / entry.path
        captured = base / entry.path
        log(f"捕获 {entry.name} {entry.path}")
        if entry.name in _DB_FAMILIES:
            method = clone_database(initial, captured, portable=portable)
            checkpoint(captured)
            details = {"method": method, "logical_bytes": captured.stat().st_size, "files": 1}
        elif entry.name == "event-log":
            with open_dir(initial.parent) as parent:
                method = clone_regular(parent, initial.name, captured, portable=portable)
            details = {"method": method, "logical_bytes": captured.stat().st_size, "files": 1}
        else:
            methods = clone_tree(initial, captured, entry.name, portable=portable)
            details = tree_size(captured) | {"capture": methods}
        evidence[str(entry.path)] = details
    return evidence


def _required_space(base: Path, families, capture: dict, scale: int, *, portable: bool) -> int:
    # COW 会共享原始不可变产物。SQLite 新页和改写后的结构化记录需要真实可用空间。
    output_bound = 0
    for entry in families:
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


def build(source: Path, destination: Path, scale: int, *, portable: bool, allow_partial: bool, log=print):
    if scale not in {1, 2, 5, 10}:
        raise ValueError("放大倍数应为 1、2、5 或 10")
    source, destination = absolute_path(source), absolute_path(destination)
    _validate_destination(source, destination)
    families = sorted(discover(source), key=lambda entry: (entry.name, entry.path))
    if not families:
        raise ValueError("源路径没有可识别的生产数据族")
    present = {entry.name for entry in families}
    missing = REQUIRED_FAMILIES - present
    if missing and not allow_partial:
        raise ValueError("源路径缺少生产数据族 " + ", ".join(sorted(missing)))
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".prod-scale-") as staging:
        stage = Path(staging)
        base, output = stage / "capture", stage / "output"
        base.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        initial_free = shutil.disk_usage(stage).free
        capture = _capture(source, base, families, portable=portable, log=log)
        available = shutil.disk_usage(stage).free
        required = _required_space(base, families, capture, scale, portable=portable)
        if available < required:
            raise ValueError(f"预计至少需要 {required} 字节，可用 {available}；选择更大的隔离卷")
        available_inodes = os.statvfs(stage).f_favail
        estimated_files = scale * sum(details["files"] for details in capture.values())
        if available_inodes > 0 and estimated_files > available_inodes:
            raise ValueError(f"预估需要 {estimated_files} 个文件 inode，可用 {available_inodes}；选择更大的隔离卷")
        remap = Remap(source, destination)
        expansion = {}
        count_by_family: Counter = Counter()
        for entry in families:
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
                count_by_family[entry.name] += sum(detail["rows"].values())
            elif entry.name == "event-log":
                lines, bad = _scale_jsonl(original, result, range(scale), remap, historical=False)
                dest_size = result.stat()
                detail = {"files": 1, "jsonl_rows": lines, "logical_bytes": dest_size.st_size,
                          "preserved_invalid_jsonl_rows": bad, "reported_blocks_bytes": dest_size.st_blocks * 512}
            else:
                detail = scale_tree(original, result, entry.name, scale, remap, portable=portable)
                count_by_family[entry.name] += detail["files"]
                if entry.name == "scheduler":
                    store = detail.get("scheduler_store", {})
                    if not store.get("jobs") or not detail["jsonl_rows"]:
                        count_by_family["scheduler"] -= detail["files"]
            expansion[str(entry.path)] = {"family": entry.name} | detail
        missing |= {key for key in REQUIRED_FAMILIES if count_by_family[key] == 0}
        if missing and not allow_partial:
            raise ValueError("缺失可验证的生产记录 " + ", ".join(sorted(missing)))
        metrics = tree_size(output)
        manifest = {
            "schema": "prod_scale_fixture.v1",
            "scale": scale,
            "source": str(source),
            "missing_families": sorted(missing),
            "capture": capture,
            "expansion": expansion,
            "families": dict(count_by_family),
            "output": metrics,
            "filesystem_free_bytes_before_capture": initial_free,
            "filesystem_free_bytes_before_expansion": available,
            "filesystem_free_bytes_before_publish": shutil.disk_usage(stage).free,
            "estimated_writes_bytes": required,
            "estimated_files": estimated_files,
            "filesystem_available_inodes_before_expansion": available_inodes,
            "contains_private_production_history": True,
            "acceptance": "fixture_only",
        }
        if os.path.lexists(destination):
            raise FileExistsError(f"目标已出现，发布取消 {destination}")
        with (output / "prod-scale-manifest.json").open("x", encoding="utf-8") as report:
            json.dump(manifest, report, ensure_ascii=False, indent=2, sort_keys=True)
            report.write("\n")
        os.rename(output, destination)
    return manifest
