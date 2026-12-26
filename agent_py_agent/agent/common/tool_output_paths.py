# LLM: 本模块是工具输出归档物理布局的跨域小权威；Memory Store、Memory Archive
# 和工具调用方只能从这里解析 owner/task 索引位置，不能互相反向导入或复制 glob 规则；
# 原生路径排序完成后释放比较缓存，再做规范路径去重，保持同一读取范围与顺序。
# 模块用途: 统一计算工具大输出根目录、历史任务目录和只读索引路径。

from __future__ import annotations

import codecs
import json
import os
import re
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock

from .home_paths import owner_run_storage_key
from .nofollow_fs import open_readonly_file_beneath
from .step_looks import step_real_path

# owner 主工具索引旁封存段清单的叶名；JSON 内容但不以 .json 结尾，正文通道不会把它当包装候选。
TOOL_OUTPUT_SEALED_MANIFEST_NAME = "index.sealed.manifest"
# 封存段叶名：首末行 UTC 日期加序号，只允许这一种形状，清单里的其它名字一律拒绝。
TOOL_OUTPUT_SEALED_SEGMENT_RE = re.compile(r"index\.sealed-\d{8}-\d{8}-\d{6}\.jsonl")
# 前台目录清单的解析边界，与派生索引单次读取字节额度同量级。
_TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES = 8 * 1024 * 1024
# 前台工具产物查找中，每类进程内续读游标允许保留的最大数量。
TOOL_OUTPUT_INDEX_LOOKUP_MAX_CURSORS = 256
TOOL_OUTPUT_INDEX_DEADLINE: ContextVar[float | None] = ContextVar("tool_output_index_deadline", default=None)


class RunPackReadError(OSError):
    """本户快照或单个归档成员不可读；保留原始原因与逻辑路径。"""

    @property
    def source_cause(self) -> BaseException:
        cause = self.__cause__ or self
        # 帧读取会在 OS 错误外附存储诊断；公开原 errno，而不摘掉异常链。
        if not isinstance(cause, OSError) and isinstance(cause.__cause__, OSError):
            return cause.__cause__
        return cause


class ToolOutputIndexLookupTimeout(Exception):
    """索引发现或核验未在本次前台预算内完成。"""


def check_tool_output_index_deadline() -> None:
    deadline = TOOL_OUTPUT_INDEX_DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise ToolOutputIndexLookupTimeout


class _SealedManifest(dict):
    def __init__(self, payload, segments, pending_segments):
        super().__init__(payload)
        self.segments = segments
        self.digests = (segments | pending_segments) if pending_segments else segments


class _ManifestRead:
    """以文件代次为单位保存 UTF-8 解码和条目解析进度。"""

    def __init__(self):
        self.lock = Lock()
        self.offset = 0
        self.buffer = ""
        self.position = 0
        self.eof = False
        self.utf8 = codecs.getincrementaldecoder("utf-8")()
        self.decoder = json.JSONDecoder()
        self.steps = self.document()
        self.needs_bytes = next(self.steps)
        self.payload = None
        self.complete = False

    def peek(self):
        while True:
            while self.position < len(self.buffer):
                char = self.buffer[self.position]
                if char not in " \t\r\n":
                    return char
                self.position += 1
            if self.eof:
                return ""
            yield from self.more()

    def more(self):
        self.buffer = self.buffer[self.position:]
        self.position = 0
        data = yield True
        self.eof = not data
        self.buffer += self.utf8.decode(data, final=self.eof)

    def value(self, depth=0):
        if depth > 32:
            raise ValueError("invalid sealed manifest depth")
        char = yield from self.peek()
        if char in ("{", "["):
            return (yield from self.container(char, depth))
        scalar_start = self.offset
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
            except ValueError:
                if self.eof:
                    raise
            else:
                if self.eof or (end < len(self.buffer) and self.buffer[end] in ",]} \t\r\n:"):
                    self.position = end
                    return value
            if self.eof:
                raise ValueError("invalid sealed manifest scalar")
            # 清单可跨片续读；异常的单个值不能无限扩大尚未解码的缓冲。
            if self.offset - scalar_start >= _TOOL_OUTPUT_MAX_FOREGROUND_MANIFEST_BYTES:
                raise ValueError("sealed manifest scalar exceeds the parsing budget")
            yield from self.more()

    def container(self, char, depth):
        mapping = char == "{"
        close = "}" if mapping else "]"
        result = {} if mapping else []
        self.position += 1
        if (yield from self.peek()) == close:
            self.position += 1
            return result
        while True:
            if mapping:
                if (yield from self.peek()) != '"':
                    raise ValueError("invalid sealed manifest object key")
                key = yield from self.value(depth + 1)
                if (yield from self.peek()) != ":":
                    raise ValueError("invalid sealed manifest object")
                self.position += 1
                result[key] = yield from self.value(depth + 1)
            else:
                result.append((yield from self.value(depth + 1)))
            separator = yield from self.peek()
            self.position += 1
            if separator == close:
                return result
            if separator != ",":
                raise ValueError("invalid sealed manifest separator")

    def document(self):
        result = yield from self.value()
        if (yield from self.peek()):
            raise ValueError("invalid sealed manifest suffix")
        if not isinstance(result, dict) or result.get("version") != 1:
            raise ValueError("invalid sealed manifest version")
        pending = result.get("pending")
        if pending is not None and (
            not isinstance(pending, dict) or not all(_identity_pair(pending.get(key)) for key in ("src", "dst"))
        ):
            raise ValueError("invalid pending segment identity")
        segments = {}
        pending_segments = {}
        for entries, digests in ((result.get("segments", []), segments),
                                 ((pending or {}).get("segments", []), pending_segments)):
            if not isinstance(entries, list):
                raise ValueError("invalid sealed manifest entries")
            for start in range(0, len(entries), 256):
                yield False
                for item in entries[start:start + 256]:
                    if not _manifest_entry_valid(item):
                        raise ValueError("invalid sealed manifest entry")
                    digests[item["name"]] = item["sha256"]
        return _SealedManifest(result, segments, pending_segments)

    def read(self, handle):
        if not self.complete:
            handle.seek(self.offset)
            while not self.complete:
                check_tool_output_index_deadline()
                data = handle.read(64 * 1024) if self.needs_bytes else None
                if data is not None:
                    self.offset += len(data)
                try:
                    self.needs_bytes = self.steps.send(data)
                except StopIteration as done:
                    self.payload = done.value
                    self.complete = True
                except (ValueError, RecursionError):
                    self.complete = True
                finally:
                    if self.complete:
                        self.buffer = ""
        return self.payload


_MANIFEST_READS = OrderedDict()
_MANIFEST_READS_LOCK = Lock()


def _file_generation(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _resume_sealed_manifest(handle):
    check_tool_output_index_deadline()
    identity = _file_generation(os.fstat(handle.fileno()))
    with _MANIFEST_READS_LOCK:
        state = _MANIFEST_READS.get(identity)
        if state is None:
            state = _ManifestRead()
            _MANIFEST_READS[identity] = state
        _MANIFEST_READS.move_to_end(identity)
        if len(_MANIFEST_READS) > TOOL_OUTPUT_INDEX_LOOKUP_MAX_CURSORS:
            _MANIFEST_READS.popitem(last=False)
    if not state.lock.acquire(blocking=False):
        raise ToolOutputIndexLookupTimeout
    try:
        payload = state.read(handle)
        if _file_generation(os.fstat(handle.fileno())) != identity:
            raise ToolOutputIndexLookupTimeout
        check_tool_output_index_deadline()
        return payload
    finally:
        state.lock.release()


def _historical_tool_output_groups(owner):
    owner = owner.resolve(strict=False)
    for namespace in ("runs", "tasks"):
        try:
            if not (owner / namespace).resolve(strict=False).is_relative_to(owner):
                continue
            groups = os.scandir(owner / namespace)
        except OSError:
            continue
        with groups:
            for group in groups:
                try:
                    yield Path(group.path) if group.is_dir() else None
                except OSError:
                    yield None


# 函数用途: 日期目录已经核实，只检查剩余几层。户内别名仍按规范目录去重。
def _historical_output_directory(owner, day, attempt):
    root = day / attempt.name
    directory = tool_output_root(root / "work")
    if os.name == "nt" or attempt.is_symlink():
        directory = directory.resolve(strict=False)
    else:
        for path in (root / "work", directory.parent, directory):
            try:
                mode = os.lstat(path).st_mode
            # absent: 尚未发表的索引仍保留路径，后续查询可以看到新文件
            except FileNotFoundError:
                break
            if stat.S_ISLNK(mode):
                directory = directory.resolve(strict=False)
                break
    if not directory.is_relative_to(owner):
        return None
    leaf = directory / "index.jsonl"
    if leaf.is_symlink() and not leaf.resolve(strict=False).is_relative_to(owner):
        return None
    return attempt.name, str(directory)


# 函数用途: 每个日期组只解析一次公共前缀，不随运行数反复检查到文件系统根。
def _historical_group_roots(group):
    try:
        owner = group.parent.parent.resolve(strict=False)
        day = group.resolve(strict=False)
        if not day.is_relative_to(owner):
            return
        attempts = os.scandir(day)
    except OSError:
        return
    with attempts:
        for attempt in attempts:
            try:
                # 旧 run 的首次索引发布只改内部目录，日期组代次不会变。
                yield _historical_output_directory(owner, day, attempt) if attempt.is_dir() else None
            except OSError:
                yield None


def _group_generation(path):
    try:
        return _file_generation(path.stat())
    except FileNotFoundError:
        return None


class _HistoricalDiscovery:
    def __init__(self, owner):
        self.lock = Lock()
        self.paths = {}
        self.stamps = {}
        self.result = None
        self.groups = _historical_tool_output_groups(owner)
        self.complete = False
        self.current = None
        self.validation = None

    def collect_group(self, group):
        if self.current is None:
            self.current = group, _group_generation(group), _historical_group_roots(group), []
        group, stamp, attempts, discovered = self.current
        for path in attempts:
            if path is not None:
                discovered.append(path)
            check_tool_output_index_deadline()
        self.current = None
        if _group_generation(group) != stamp:
            self.current = group, _group_generation(group), _historical_group_roots(group), []
            raise ToolOutputIndexLookupTimeout
        self.paths[group] = discovered
        self.stamps[group] = stamp
        self.result = None

    def read(self):
        while not self.complete:
            check_tool_output_index_deadline()
            if self.current is not None:
                self.collect_group(self.current[0])
                continue
            try:
                group = next(self.groups)
            except StopIteration:
                self.complete = True
            else:
                if group is not None:
                    self.collect_group(group)
        self.validate()

    def validate(self):
        if self.validation is None:
            self.validation = iter(self.stamps)
        if self.current is not None:
            self.collect_group(self.current[0])
        while True:
            check_tool_output_index_deadline()
            group = next(self.validation, None)
            if group is None:
                self.validation = None
                return
            if _group_generation(group) != self.stamps[group]:
                self.collect_group(group)


class _HistoricalIndexPaths(tuple):
    def __new__(cls, paths, root, state, *, packed=(), discover=None, loose=None):
        instance = super().__new__(cls, paths)
        instance.root = root
        instance.state = state
        instance.packed = frozenset(packed)
        instance.discover = discover
        instance.loose = loose
        return instance

    def with_packed(self, discover):
        return self.merge_packed(discover(self.root), discover=discover)

    def merge_packed(self, packed, *, discover=None):
        runs = sorted(
            (p for p in (*self, *packed) if len(p.parents) > 5 and p.parents[5].name == "runs"),
            key=lambda p: (p.parents[4].name, p.parents[3].name),
        )
        tasks = (p for p in self if len(p.parents) <= 5 or p.parents[5].name != "runs")
        combined = _HistoricalIndexPaths(dict.fromkeys((*runs, *tasks)), self.root, self.state,
                                         packed=packed, discover=discover, loose=self)
        check_tool_output_index_deadline()
        return combined

    def refreshed(self):
        self.state.validate()
        loose = _finish_historical_discovery(self.root, self.state, validate=False)
        if self.discover is None:
            return loose
        return self if self.loose is loose else loose.with_packed(self.discover)


def revalidate_historical_tool_output_index_paths(paths):
    return paths.refreshed() if isinstance(paths, _HistoricalIndexPaths) else paths


_HISTORICAL_DISCOVERIES = OrderedDict()
_HISTORICAL_DISCOVERIES_LOCK = Lock()


def historical_tool_output_index_paths(root: Path) -> _HistoricalIndexPaths:
    if TOOL_OUTPUT_INDEX_DEADLINE.get() is None:
        state = _HistoricalDiscovery(root)
        return _finish_historical_discovery(root, state)
    identity = []
    for parent in (root, root / "runs", root / "tasks"):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            identity.append(None)
        else:
            identity.append(_file_generation(info)[:2] if parent == root else _file_generation(info))
    key = root, tuple(identity)
    with _HISTORICAL_DISCOVERIES_LOCK:
        state = _HISTORICAL_DISCOVERIES.get(key)
        if state is None:
            state = _HistoricalDiscovery(root)
            _HISTORICAL_DISCOVERIES[key] = state
        _HISTORICAL_DISCOVERIES.move_to_end(key)
        if len(_HISTORICAL_DISCOVERIES) > TOOL_OUTPUT_INDEX_LOOKUP_MAX_CURSORS:
            _HISTORICAL_DISCOVERIES.popitem(last=False)
    if not state.lock.acquire(blocking=False):
        raise ToolOutputIndexLookupTimeout
    try:
        result = _finish_historical_discovery(root, state)
        with _HISTORICAL_DISCOVERIES_LOCK:
            if _HISTORICAL_DISCOVERIES.get(key) is state:
                _HISTORICAL_DISCOVERIES.pop(key)
        return result
    finally:
        state.lock.release()


def _finish_historical_discovery(root, state, *, validate=True):
    if validate:
        state.read()
    if state.result is None:
        # 每组内的目录深度相同。按原路径组件排序，只在发布时构造 Path，避免续读游标保留组件缓存。
        groups = sorted(state.paths, key=lambda group: (group.parent.name == "tasks", group))
        loose_paths = [
            Path(os.path.join(resolved, "index.jsonl"))
            for group in groups
            for _, resolved in sorted(state.paths[group], key=lambda pair: Path(pair[0]))
        ]
        state.result = _HistoricalIndexPaths(dict.fromkeys(loose_paths), root, state)
    check_tool_output_index_deadline()
    return state.result


# LLM: Canonical writes always use the exact root's blobs directory; lookup expansion belongs
# to the separate read helpers below and must not change the write target.
# 函数用途: 返回一个 owner 或任务根下唯一的工具输出写入目录。
def tool_output_root(root: str | Path) -> Path:
    return Path(root) / "blobs" / "tool_outputs"


# 函数用途: 拒绝重定向到链接的索引，尚无散件的规范路径仍可由归档读取器查包。
def task_tool_output_index(owner: Path, folder: Path) -> Path | None:
    path = tool_output_root(folder / "work") / "index.jsonl"
    if not path.is_relative_to(owner) or path.resolve(strict=False) != path:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    # keep: 不可读的索引不能证明没有调用，保留原件供下次核验。
    except OSError:
        return None
    return path if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None


# 函数用途: 先用核实过的任务目录，缺绑定的旧事件仍可按本地日前后各一天找运行记录。
def tool_output_index_paths_for_tasks(root, tasks, *, bound_indexes) -> tuple[Path, ...]:
    owner = Path(root).expanduser().resolve(strict=False)
    primary = tool_output_root(owner)
    paths = []
    if primary.resolve(strict=False).is_relative_to(owner):
        paths.extend(tool_output_index_paths_for_lookup(owner, include_history=False))
    indexes = set()
    for task_id, created_at in tasks:
        if task_id in bound_indexes:
            indexes.add(bound_indexes[task_id])
            continue
        try:
            day = datetime.fromisoformat(created_at).astimezone().date()
            key = owner_run_storage_key(task_id)
            dates = (day - timedelta(days=1), day, day + timedelta(days=1))
        # absent: 坏时间或不可编码的任务编号不能定位目录，只查本户公共索引
        except (ValueError, OSError, OverflowError):
            continue
        for date in dates:
            folder = owner / "runs" / date.isoformat() / key
            if (index := task_tool_output_index(owner, folder)) is not None:
                indexes.add(index)
    paths.extend(sorted(indexes))
    return tuple(dict.fromkeys(resolved for path in paths
                               if (resolved := path.resolve(strict=False)).is_relative_to(owner)))


# LLM: Callers scan metadata-only JSONL indexes, never artifact bodies, when verifying refs.
#   隐式历史查找把 owner 主索引的封存段（清单登记、旧到新）排在主索引前，读者无需改动即可看到冷行；
#   显式来源（回合标记/自动 Compact 窗口）只含原 index.jsonl，不展开封存段。
# 函数用途: 显式来源只规范化去重；未提供来源的历史查找仍覆盖 owner 的全部原索引及其封存段。
def tool_output_index_paths_for_lookup(
    root: str | Path, *, index_paths: Sequence[Path] | None = None, include_history: bool = True,
    discover_history: Callable[[Path], _HistoricalIndexPaths] = historical_tool_output_index_paths,
) -> tuple[Path, ...]:
    if index_paths is not None:
        return tuple(dict.fromkeys(step_real_path(Path(path).expanduser()) for path in index_paths))
    owner = tool_output_root(root)
    if include_history:
        owner = step_real_path(owner.expanduser())
    sealed = sealed_tool_output_index_paths_in(owner)
    if include_history:
        paths = discover_history(Path(root))
        history = (
            path for path in paths
            if os.path.lexists(os.path.dirname(os.fspath(path))) or path in paths.packed
        )
    else:
        history = ()
    return tuple(dict.fromkeys((*sealed, owner / "index.jsonl", *history)))


# 清单由写端原子替换。按打开的文件代次续读，完整解析且全量校验后才发布。
def read_tool_output_index_manifest(directory: str | Path, *, trusted_root=None) -> dict | None:
    try:
        leaf = Path(directory) / TOOL_OUTPUT_SEALED_MANIFEST_NAME
        if trusted_root is None:
            descriptor = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        else:
            descriptor = open_readonly_file_beneath(trusted_root, ("blobs", "tool_outputs", leaf.name))
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            load = json.load if TOOL_OUTPUT_INDEX_DEADLINE.get() is None else _resume_sealed_manifest
            payload = load(handle)
    except (OSError, ValueError):
        return None
    return payload if _manifest_shape_valid(payload) else None


# LLM: 纯形状校验；段名只能是固定正则，身份对是两个非负整数，任何越界值都使整个清单失效而不是部分采信。
# 函数用途: 判断封存段清单的版本、段条目与进行中压缩记录是否合法。
def _manifest_shape_valid(payload: object) -> bool:
    if isinstance(payload, _SealedManifest):
        return True
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return False
    pending = payload.get("pending")
    if pending is not None and (
        not isinstance(pending, dict) or not all(_identity_pair(pending.get(key)) for key in ("src", "dst"))
    ):
        return False
    return all(
        isinstance(entries, list) and all(map(_manifest_entry_valid, entries))
        for entries in (payload.get("segments", []), (pending or {}).get("segments", []))
    )


def _manifest_entry_valid(item):
    return (
        isinstance(item, dict) and isinstance(item.get("name"), str)
        and TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(item["name"]) is not None
        and isinstance(item.get("sha256"), str) and len(item["sha256"]) == 64
    )


def sealed_tool_output_manifest_digests(manifest: dict) -> dict[str, str]:
    if isinstance(manifest, _SealedManifest):
        return manifest.digests
    pending = manifest.get("pending") or {}
    return {item["name"]: item["sha256"]
            for entries in (manifest.get("segments", ()), pending.get("segments", ())) for item in entries}



# 函数用途: 判断值是否为两个非负整数组成的文件身份对。
def _identity_pair(value: object) -> bool:
    return (isinstance(value, list) and len(value) == 2
            and all(type(item) is int and item >= 0 for item in value))


# LLM: 进行中压缩的段在主索引仍是源身份时不可见（其行仍在主索引里，避免重复）；主索引已换成目标或身份未知时可见，
#   因而换名与段可见同时生效，崩溃窗口只会出现重复行而不会丢行。只 lstat 一次主索引，不枚举目录。
# 函数用途: 返回一个工具输出目录下当前应被查找的封存段路径，旧段在前。
def sealed_tool_output_index_paths_in(directory: str | Path, *, trusted_root=None) -> tuple[Path, ...]:
    base = Path(directory)
    manifest = read_tool_output_index_manifest(base, trusted_root=trusted_root)
    return tuple(base / name for name in _visible_sealed_index_names(base, manifest)) if manifest is not None else ()


def sealed_tool_output_index_digests_in(directory: Path, *, trusted_root: Path) -> dict[Path, str]:
    manifest = read_tool_output_index_manifest(directory, trusted_root=trusted_root)
    if manifest is None:
        return {}
    digests = sealed_tool_output_manifest_digests(manifest)
    return {directory / name: digests[name] for name in _visible_sealed_index_names(directory, manifest)}


def _visible_sealed_index_names(base, manifest):
    names = (list(manifest.segments) if isinstance(manifest, _SealedManifest)
             else [item["name"] for item in manifest.get("segments") or []])
    pending = manifest.get("pending")
    if pending and pending.get("segments"):
        try:
            info = os.lstat(base / "index.jsonl")
            visible = [info.st_dev, info.st_ino] != pending["src"]
        except OSError:
            visible = True
        if visible:
            names.extend(item["name"] for item in pending["segments"])
    return dict.fromkeys(names)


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


__all__ = [
    "TOOL_OUTPUT_SEALED_MANIFEST_NAME",
    "TOOL_OUTPUT_SEALED_SEGMENT_RE",
    "read_tool_output_index_manifest",
    "sealed_tool_output_index_paths_in",
    "tool_output_index_paths_for_lookup",
    "tool_output_index_paths_for_tasks",
    "tool_output_root",
]
