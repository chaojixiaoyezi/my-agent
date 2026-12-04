# LLM: 本模块是工具输出归档物理布局的跨域小权威；Memory Store、Memory Archive
# 和工具调用方只能从这里解析 owner/task 索引位置，不能互相反向导入或复制 glob 规则；
# 原生路径排序完成后释放比较缓存，再做规范路径去重，保持同一读取范围与顺序。
# 模块用途: 统一计算工具大输出根目录、历史任务目录和只读索引路径。

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path

# owner 主工具索引旁封存段清单的叶名；JSON 内容但不以 .json 结尾，正文通道不会把它当包装候选。
TOOL_OUTPUT_SEALED_MANIFEST_NAME = "index.sealed.manifest"
# 封存段叶名：首末行 UTC 日期加序号，只允许这一种形状，清单里的其它名字一律拒绝。
TOOL_OUTPUT_SEALED_SEGMENT_RE = re.compile(r"index\.sealed-\d{8}-\d{8}-\d{6}\.jsonl")
# 前台目录清单的解析边界，与派生索引单次读取字节额度同量级。
_TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES = 8 * 1024 * 1024
TOOL_OUTPUT_INDEX_DEADLINE: ContextVar[float | None] = ContextVar("tool_output_index_deadline", default=None)


class ToolOutputIndexLookupTimeout(Exception):
    """索引发现或核验未在本次前台预算内完成。"""


def check_tool_output_index_deadline() -> None:
    deadline = TOOL_OUTPUT_INDEX_DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise ToolOutputIndexLookupTimeout


def _load_sealed_manifest(handle, *, bounded: bool):
    if not bounded:
        return json.loads(handle.read())
    check_tool_output_index_deadline()
    if os.fstat(handle.fileno()).st_size > _TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES:
        raise ToolOutputIndexLookupTimeout
    raw = handle.read(_TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES + 1)
    if len(raw) > _TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES:
        raise ToolOutputIndexLookupTimeout
    check_tool_output_index_deadline()
    payload = json.loads(raw)
    check_tool_output_index_deadline()
    return payload


def _historical_tool_output_roots(namespace: Path):
    check_tool_output_index_deadline()
    try:
        groups = os.scandir(namespace)
    except OSError:
        return
    # 保留原两级通配及别名顺序，最终仍由调用方验证认证根和父目录。
    with groups:
        for group in groups:
            check_tool_output_index_deadline()
            try:
                if not group.is_dir():
                    continue
                with os.scandir(group.path) as attempts:
                    for attempt in attempts:
                        check_tool_output_index_deadline()
                        directory = Path(attempt.path) / "work" / "blobs" / "tool_outputs"
                        try:
                            directory.lstat()
                        except OSError:
                            continue
                        yield directory
            except OSError:
                continue


# LLM: Canonical writes always use the exact root's blobs directory; lookup expansion belongs
# to the separate read helpers below and must not change the write target.
# 函数用途: 返回一个 owner 或任务根下唯一的工具输出写入目录。
def tool_output_root(root: str | Path) -> Path:
    return Path(root) / "blobs" / "tool_outputs"


# LLM: 查找覆盖新 runs 与原处保留的旧 tasks 索引，保持两层有界遍历；不改变归档写入身份。
#   先沿原 Path 比较规则排序，再重建同值 Path，避免比较用的组件缓存与规范化结果同时驻留；
#   不缓存目录或权限，每次重新枚举；改动需复核 tool_ref 测量、scope 与路径顺序回归。
# 函数用途: 只读枚举 owner 的工具输出目录，保留原引用范围和顺序，并及时释放路径排序的临时缓存。
def tool_output_roots_for_lookup(root: str | Path) -> tuple[Path, ...]:
    base = Path(root)
    roots = [tool_output_root(base)]
    for namespace in ("runs", "tasks"):
        roots.extend(Path(str(item)) for item in sorted(_historical_tool_output_roots(base / namespace)))
    return _unique_paths(roots)


# LLM: Callers scan metadata-only JSONL indexes, never artifact bodies, when verifying refs.
#   隐式历史查找把 owner 主索引的封存段（清单登记、旧到新）排在主索引前，读者无需改动即可看到冷行；
#   显式来源（回合标记/自动 Compact 窗口）只含原 index.jsonl，不展开封存段。
# 函数用途: 显式来源只规范化去重；未提供来源的历史查找仍覆盖 owner 的全部原索引及其封存段。
def tool_output_index_paths_for_lookup(
    root: str | Path, *, index_paths: Sequence[Path] | None = None, include_history: bool = True,
) -> tuple[Path, ...]:
    if index_paths is not None:
        return tuple(dict.fromkeys(Path(path).expanduser().resolve(strict=False) for path in index_paths))
    roots = tool_output_roots_for_lookup(root) if include_history else (tool_output_root(root),)
    sealed = sealed_tool_output_index_paths_in(roots[0]) if roots else ()
    return (*sealed, *(item / "index.jsonl" for item in roots))


# LLM: 清单只由 tool_outputs 通道原子替换；只读 nofollow 打开，缺失、损坏或形状不符一律视为无封存段（旧单文件布局）。
# 函数用途: 读取并校验一个工具输出目录的封存段清单，返回字典或 None。
def read_tool_output_index_manifest(directory: str | Path) -> dict | None:
    try:
        descriptor = os.open(Path(directory) / TOOL_OUTPUT_SEALED_MANIFEST_NAME, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            payload = _load_sealed_manifest(handle, bounded=TOOL_OUTPUT_INDEX_DEADLINE.get() is not None)
    except (OSError, ValueError):
        return None
    return payload if _manifest_shape_valid(payload) else None


# LLM: 纯形状校验；段名只能是固定正则，身份对是两个非负整数，任何越界值都使整个清单失效而不是部分采信。
# 函数用途: 判断封存段清单的版本、段条目与进行中压缩记录是否合法。
def _manifest_shape_valid(payload: object) -> bool:
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return False
    pending = payload.get("pending")
    entries = list(payload.get("segments") or [])
    if pending is not None:
        if not isinstance(pending, dict) or not all(_identity_pair(pending.get(key)) for key in ("src", "dst")):
            return False
        entries.extend(pending.get("segments") or [])
    return isinstance(payload.get("segments", []), list) and all(
        isinstance(item, dict) and isinstance(item.get("name"), str)
        and TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(item["name"]) is not None
        and isinstance(item.get("sha256"), str) and len(item["sha256"]) == 64
        for item in entries
    )


# 函数用途: 判断值是否为两个非负整数组成的文件身份对。
def _identity_pair(value: object) -> bool:
    return (isinstance(value, list) and len(value) == 2
            and all(type(item) is int and item >= 0 for item in value))


# LLM: 进行中压缩的段在主索引仍是源身份时不可见（其行仍在主索引里，避免重复）；主索引已换成目标或身份未知时可见，
#   因而换名与段可见同时生效，崩溃窗口只会出现重复行而不会丢行。只 lstat 一次主索引，不枚举目录。
# 函数用途: 返回一个工具输出目录下当前应被查找的封存段路径，旧段在前。
def sealed_tool_output_index_paths_in(directory: str | Path) -> tuple[Path, ...]:
    base = Path(directory)
    manifest = read_tool_output_index_manifest(base)
    if manifest is None:
        return ()
    names = [item["name"] for item in manifest.get("segments") or []]
    pending = manifest.get("pending")
    if pending and pending.get("segments"):
        try:
            info = os.lstat(base / "index.jsonl")
            visible = [info.st_dev, info.st_ino] != pending["src"]
        except OSError:
            visible = True
        if visible:
            names.extend(item["name"] for item in pending["segments"])
    return tuple(base / name for name in dict.fromkeys(names))


# LLM: 回合开始只量明确来源（默认 owner 主索引），不枚举 runs/tasks；明确来源尚未创建时记零身份而不丢路径。
#   收尾仅在 inode 未换、长度未缩且标记前一字节为 LF 时从标记读起（tool_index_stream 核验），否则仍整读。
# 函数用途: 记录 owner 工具输出主索引的回合起点 [dev, ino, size]，缺失或不可读时返回空。
def tool_output_index_marks(root: str | Path, *, index_paths: Sequence[Path] | None = None) -> dict[str, list[int]]:
    paths = (tool_output_root(root) / "index.jsonl",) if index_paths is None else index_paths
    marks: dict[str, list[int]] = {}
    for index in tool_output_index_paths_for_lookup(root, index_paths=paths):
        try:
            info = os.stat(index)
        except FileNotFoundError:
            if index_paths is not None:
                marks[str(index)] = [0, 0, 0]
            continue
        except OSError:
            if index_paths is not None:
                raise
            continue
        marks[str(index)] = [info.st_dev, info.st_ino, info.st_size]
    return marks


# LLM: Path identity is lexical-resolved and fail-soft; an invalid path cannot widen lookup.
# 函数用途: 保持目录原顺序去重，并忽略无法安全解析的条目。
def _unique_paths(paths: list[Path]) -> tuple[Path, ...]:
    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        check_tool_output_index_deadline()
        try:
            resolved = path.expanduser().resolve(strict=False)
        except OSError:
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            unique.append(resolved)
    return tuple(unique)


__all__ = [
    "TOOL_OUTPUT_SEALED_MANIFEST_NAME",
    "TOOL_OUTPUT_SEALED_SEGMENT_RE",
    "read_tool_output_index_manifest",
    "sealed_tool_output_index_paths_in",
    "tool_output_index_paths_for_lookup",
    "tool_output_root",
    "tool_output_roots_for_lookup",
]
