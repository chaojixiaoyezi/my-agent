
from __future__ import annotations

import fnmatch
import heapq
import json
import os
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple

from ..common.cancellation import raise_if_cancelled
from ..common.nofollow_fs import NoFollowPathError
from ..path_access_policy import (
    PATH_SCOPE_FULL,
    PATH_SCOPE_NORMAL,
    PATH_SCOPE_OWNER_WALL,
    directory_real_path,
)
from ._filesystem_helpers import (
    _FALLBACK_SCAN_MAX_FILES,
    _FALLBACK_SCAN_MAX_SECONDS,
    _MAX_PATH_CHARS,
    _bool_param,
    _discovery_result_envelope,
    _ignored_discovery_fallback_notice,
    _int_param,
    _internal_agent_status_ref,
    _internal_agent_status_run_id,
    _optional_path,
    _safe_discovery_path,
    _text_param,
    path_resolution_error_outcome,
)
from ._filesystem_read import (
    _COMMON_FILE_DISCOVERY_IGNORES,
    UNWALLED_NORMAL_EXCEPTIONS_NOTE,
    FileSystemAccessOptions,
    FileSystemTool,
)
from ._filesystem_write import _open_anchored_dir, _stat_anchored_leaf
from .filesystem_path_recovery import MissingPathRequest, missing_path_result
from .models import (
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    os_error_outcome,
)

_LIST_FILES_DESCRIPTION_BASE = "列目录，可递归过滤。按 next_after_entry 续页，scan_incomplete 表示未扫完。"
_LIST_FILES_FULL_NOTE = "可直接列任意绝对路径（含工作区外），无需 shell 或 capability_request。"
_LIST_FILES_SCOPE_NOTES = {
    PATH_SCOPE_OWNER_WALL: (
        "仅列本人目录、shared 和任务授权的外部工作区。遇 PATH_OWNER_SCOPE_BLOCKED 勿重试，如实说明缺哪个文件。"
    ),
    PATH_SCOPE_FULL: _LIST_FILES_FULL_NOTE,
    PATH_SCOPE_NORMAL: _LIST_FILES_FULL_NOTE + UNWALLED_NORMAL_EXCEPTIONS_NOTE,
}


class ListFilesTool(FileSystemTool):

    path_scope_description_base = _LIST_FILES_DESCRIPTION_BASE
    path_scope_notes = _LIST_FILES_SCOPE_NOTES
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(parameter_names=("path",)),
        promotes_task=True,
    )

    def __init__(
        self,
        workspace_root: Path,
        max_entries: int,
        workspace_roots: list[Path] | None = None,
        access_options: FileSystemAccessOptions | None = None,
    ):
        super().__init__(
            workspace_root,
            workspace_roots,
            access_options,
        )
        self.max_entries = max_entries
        self.model_spec = build_list_files_model_spec()

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        try:
            request = _list_files_request_from_params(params, self.max_entries)
            target = self.resolve_path(request.raw_path)
        except ValueError as exc:
            # 参数/路径解析失败是"改参数可修"；路径策略拒绝则按原权限码上报并标 authorization，
            # 供"连续失败即停"统计识别，避免工具在无权路径上空转。
            return path_resolution_error_outcome("list_files", exc)
        try:
            state = _list_target_state(self, target)
        except OSError as exc:
            return os_error_outcome("list_files", exc, action_label="列举目录", effect_outcome="not_started", stage="list", is_mutating=False)
        if state == "missing":
            return missing_path_result(MissingPathRequest(
                tool_name="list_files",
                raw_path=request.raw_path,
                target=target,
                workspace_roots=self.workspace_roots,
                display_path=self.display_path(target),
                expected_kind="any",
                retry_tool="list_files",
            decide_access=self.check_path_access,
            ))
        internal_ref = _internal_agent_status_ref(target, include_agent_directory=True)
        if internal_ref:
            return ToolHandlerOutcome(
                "list_files",
                False,
                json.dumps(internal_ref, ensure_ascii=False, indent=2),
                error_code="WRONG_STATUS_SURFACE",
            )
        if state == "file":
            return ToolHandlerOutcome("list_files", True, self.display_path(target))
        try:
            return self._list_target(target, request)
        except OSError as exc:
            return os_error_outcome("list_files", exc, action_label="列举目录", effect_outcome="not_started", stage="list", is_mutating=False)

    def _list_target(self, target: Path, request: _ListFilesRequest) -> ToolHandlerOutcome:
        deadline = time.monotonic() + _FALLBACK_SCAN_MAX_SECONDS
        collected = _collect_list_entries(self, target, request, deadline=deadline)
        included_ignored_fallback = False
        if (
            not collected.entries
            and collected.seen == 0
            and bool(request.file_glob)
            and not request.include_ignored
            and not request.include_ignored_explicit
            and (not request.after_entry or _cursor_in_ignored_entries(target, request))
        ):
            fallback_request = replace(request, include_ignored=True)
            collected = _collect_list_entries(self, target, fallback_request, deadline=deadline)
            included_ignored_fallback = bool(collected.entries)
        lines = list(collected.entries)
        if included_ignored_fallback:
            lines.insert(0, _ignored_discovery_fallback_notice())
        if notice := _list_page_notice(request, collected):
            lines.append(notice)
        envelope = _discovery_result_envelope(
            _offset_page_window(
                _OffsetPageWindowRequest(
                    tool="list_files",
                    source_path=self.display_path(target),
                    offset=request.offset,
                    limit=request.limit,
                    returned=len(collected.entries),
                    has_more=collected.has_more,
                )
            ),
            included_ignored_fallback=included_ignored_fallback,
        )
        envelope.update(
            next_after_entry=collected.next_after_entry,
            scan_incomplete=collected.scan_incomplete,
        )
        return ToolHandlerOutcome(
            "list_files",
            True,
            "\n".join(lines) or "目录为空",
            result_envelope=envelope,
        )

    def _list_item_visible(
        self,
        item: Path,
        *,
        is_dir: bool,
        is_file: bool,
        request: _ListFilesRequest,
        display: str | None = None,
    ) -> bool:
        if (is_dir and not request.include_dirs) or (is_file and not request.include_files):
            return False
        if not request.file_glob:
            return True
        # 名称命中时不再计算显示路径；选取阶段对宽目录的每个叶调用本谓词，由遍历给出同值的显示路径。
        return fnmatch.fnmatch(item.name, request.file_glob) or fnmatch.fnmatch(
            self.display_path(item) if display is None else display, request.file_glob,
        )


@dataclass(frozen=True)
class _ListFilesRequest:
    raw_path: str
    recursive: bool
    limit: int
    offset: int
    max_depth: int
    file_glob: str
    include_dirs: bool
    include_files: bool
    include_ignored: bool
    include_ignored_explicit: bool
    after_entry: str = ""


@dataclass(frozen=True)
class _CollectedListEntries:
    entries: list[str]
    seen: int
    has_more: bool
    next_after_entry: str
    scan_incomplete: bool


@dataclass(frozen=True)
class _OffsetPageWindowRequest:
    tool: str
    source_path: str
    offset: int
    limit: int
    returned: int
    has_more: bool


def _list_files_request_from_params(params: dict[str, Any], max_entries: int) -> _ListFilesRequest:
    after_entry = params.get("after_entry", "")
    if (not isinstance(after_entry, str) or "\0" in after_entry or
            len(after_entry) > _MAX_PATH_CHARS or ".." in Path(after_entry).parts):
        raise ValueError(
            f"after_entry 须为不超过 {_MAX_PATH_CHARS} 字符且不含空字符或上级跳转的路径字符串。"
            "请复制上一页的 next_after_entry，或省略该字段。未扫描目录。"
        )
    return _ListFilesRequest(
        raw_path=_optional_path(params.get("path", "."), default="."),
        recursive=_bool_param(params.get("recursive", False), default=False),
        limit=min(
            _int_param(params.get("limit"), name="limit", default=max_entries, min_value=1),
            max_entries,
        ),
        offset=_int_param(params.get("offset"), name="offset", default=0, min_value=0),
        max_depth=_int_param(params.get("max_depth"), name="max_depth", default=0, min_value=0),
        file_glob=_text_param(
            params.get("file_glob", ""),
            name="file_glob",
            max_chars=200,
            allow_empty=True,
            strip=True,
        ),
        include_dirs=_bool_param(params.get("include_dirs", True), default=True),
        include_files=_bool_param(params.get("include_files", True), default=True),
        include_ignored=_bool_param(params.get("include_ignored", False), default=False),
        include_ignored_explicit="include_ignored" in params,
        after_entry=after_entry,
    )


def _cursor_in_ignored_entries(target: Path, request: _ListFilesRequest) -> bool:
    cursor = target / request.after_entry
    if not cursor.is_relative_to(target):
        return False
    parts = cursor.relative_to(target).parts
    # 递归模式只忽略目录名。返回的目录游标保留斜杠，区分同名的普通文件。
    if request.recursive and not request.after_entry.endswith("/"):
        parts = parts[:-1]
    return any(part in _COMMON_FILE_DISCOVERY_IGNORES for part in parts)


def _collect_list_entries(
    tool: ListFilesTool,
    target: Path,
    request: _ListFilesRequest,
    *,
    deadline: float,
) -> _CollectedListEntries:
    walk = _LazyListWalk(tool, target, request)
    entries: list[str] = []
    seen = 0
    last_item = None
    suffix = ""
    has_more = False
    # 限时只能在已交付至少一条之后生效，否则 offset 或稀疏 glob 无法用末条游标推进。
    while (found := walk.next_visible(deadline=deadline if entries else None)) is not None:
        item, is_dir = found
        if seen < request.offset:
            seen += 1
            continue
        if len(entries) >= request.limit:
            has_more = True
            break
        last_item = item
        suffix = "/" if is_dir else ""
        entries.append(tool.display_path(item) + suffix)
        seen += 1
    raise_if_cancelled()
    has_more = has_more or walk.scan_incomplete
    cursor = last_item.relative_to(target).as_posix() + suffix if has_more and last_item is not None else ""
    return _CollectedListEntries(entries, seen, has_more, cursor, walk.scan_incomplete)


def _list_page_notice(request: _ListFilesRequest, collected: _CollectedListEntries) -> str:
    seen = collected.seen
    if collected.scan_incomplete:
        notice = f"... 扫描达到时间预算，next_offset={seen} limit={request.limit}"
    elif collected.has_more:
        notice = f"... 已截断，next_offset={seen} limit={request.limit}；继续查看请再次调用 list_files 并传入 offset={seen}"
    elif len(collected.entries) >= request.limit:
        return f"... 本页已满，next_offset={seen} limit={request.limit}；如需确认还有没有结果，可继续传入 offset={seen}"
    else:
        return ""
    if not collected.next_after_entry:
        return notice
    cursor = json.dumps(collected.next_after_entry, ensure_ascii=False)
    return f"{notice}；next_after_entry={cursor}，可保持其余筛选并传入 after_entry={cursor} 继续，省略 offset。"


_ListKey = tuple[str, str]


def _path_sort_key(text: str) -> _ListKey:
    return (text.lower(), text)


# 目录身份取跟随链接后的 (st_dev, st_ino)，联接点因此绑定其目标；路径已不是目录时返回 None。
def _directory_identity(directory: str) -> tuple[int, int] | None:
    info = os.stat(directory)
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


class _ListWalkNode(NamedTuple):
    key: _ListKey
    scan_directory: str
    depth: int
    is_dir: bool = False
    is_symlink: bool = False
    is_file: bool = False
    resume_scan: bool = False
    resolved_directory: Path | None = None
    is_reparse_point: bool = False
    # 待下钻目录在已核验的父目录选取窗口内记录的身份；根目录首轮选取时为 None。
    identity: tuple[int, int] | None = None


def _list_target_state(tool: ListFilesTool, target: Path) -> str:
    try:
        if (fd := _open_anchored_dir(target, tool.granted_external_roots)) is not None:
            try:
                info = _stat_anchored_leaf(fd, target)
                return "missing" if info is None else "file" if stat.S_ISREG(info.st_mode) else "dir"
            finally:
                os.close(fd)
        if (root_fd := _open_anchored_dir(target, tool.granted_external_roots, parent=False)) is not None:
            os.close(root_fd)
            return "dir"
    except FileNotFoundError:
        return "missing"
    return "missing" if not target.exists() else "file" if target.is_file() else "dir"


# 子目录已消失或不再是目录时不记录身份：条目照常判定，延迟下钻因缺少身份而跳过。
def _bind_directory_identity(child: _ListWalkNode, dir_fd: int | None = None) -> _ListWalkNode:
    try:
        if dir_fd is None:
            return child._replace(identity=_directory_identity(child.key[1]))
        info = os.stat(Path(child.key[1]).name, dir_fd=dir_fd, follow_symlinks=False)
        return child._replace(identity=(info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None)
    except OSError:  # absent: 子目录在枚举后消失或不可访问时不记录身份，延迟下钻按缺失跳过
        return child


class _LazyListWalk:
    """按原排序增量扫描，堆里只放已触及目录的有界批次和继续扫描的位置。"""

    # 每次目录选取最多保留 4096 项，用继续扫描标记推进超宽目录。
    _MAX_BATCH_ENTRIES = 4_096
    # 无序枚举和堆出队每 256 项检查一次取消。
    _CANCELLATION_CHECK_ENTRIES = 256

    def __init__(
        self,
        tool: FileSystemTool,
        target: Path,
        request: _ListFilesRequest,
        *,
        file_filter: Callable[[str, str], bool] | None = None,
        scan_after: str = "",
    ):
        self._tool = tool
        self._target = target
        self._request = request
        self._file_filter = file_filter
        self._after_key = _path_sort_key((target / request.after_entry).as_posix()) if request.after_entry else None
        # 发现模式的已处理位置可以越过最后交付项（含空目录或全被筛掉的目录），续扫取两者中较后的位置。
        self._root_prefix = target.as_posix().rstrip("/") + "/"
        if scan_after:
            scan_key = _path_sort_key(self._root_prefix + scan_after)
            self._after_key = scan_key if self._after_key is None else max(self._after_key, scan_key)
        self._resume_key = self._after_key or _path_sort_key(self._root_prefix)
        # position 只记录调用方已消费的有序位置；刚交出、尚未被消费的条目不计入。
        self.position: _ListKey | None = None
        self._yielded: _ListKey | None = None
        self.examined = 0
        self.limit_reason = ""
        self._pending: list[_ListWalkNode] = []
        self._visited = 0
        self.scan_incomplete = False
        self._schedule_descent(target.as_posix(), depth=0)

    @classmethod
    def for_discovery(
        cls, tool: FileSystemTool, target: Path, *, include_ignored: bool,
        after_entry: str, file_filter: Callable[[str, str], bool], scan_after: str = "",
    ) -> _LazyListWalk:
        request = _ListFilesRequest(
            ".", True, 0, 0, 0, "", False, True, include_ignored, True, after_entry,
        )
        return cls(tool, target, request, file_filter=file_filter, scan_after=scan_after)

    def processed_entry(self) -> str:
        """返回已越过续扫起点的已处理位置（根相对，目录选取位置以 / 结尾）；尚无进展时为空。"""
        return "" if self.position is None else self.position[1][len(self._root_prefix):]

    def _consume(self, key: _ListKey) -> None:
        if key > self._resume_key:
            self.position = key

    def _discovery_stop(self, node: _ListWalkNode, deadline: float | None) -> bool:
        # 只有越过续扫起点后才停：零命中页也必须严格前进，不会每次重做同一前缀后原地返回。
        # 文件工作量预算只在开始新的目录选取前检查，已开始的单目录选取作为原子步骤完成。
        if self.position is None:
            return False
        if deadline is not None and time.monotonic() >= deadline:
            self.limit_reason = "time_limit"
            return True
        if node.scan_directory and self.examined >= _FALLBACK_SCAN_MAX_FILES:
            self.limit_reason = "file_limit"
            return True
        return False

    def _schedule_descent(
        self, directory: str, *, depth: int, resolved_directory: Path | None = None,
        identity: tuple[int, int] | None = None,
    ) -> None:
        # "/" 中断 Unicode 大小写上下文。每个后代的排序键都大于这个前缀，
        # 所以能按真实全局顺序延迟下钻，即使相邻目录仅大小写不同。
        prefix = directory.rstrip("/") + "/"
        heapq.heappush(
            self._pending,
            _ListWalkNode(
                _path_sort_key(prefix), directory, depth, resolved_directory=resolved_directory, identity=identity,
            ),
        )

    def _leaf_display(self, directory: str) -> Callable[[str, str], str]:
        # display_path 逐项按深度构造路径；同一目录的普通子项与目录同属工作区内或外，显示路径即目录显示加名称。
        # 子项本身是工作区根时归属会变，仍逐项调用 display_path。
        parent = Path(directory)
        base = self._tool.display_path(parent)
        roots = (self._tool.workspace_root, *self._tool.workspace_roots)
        exact = {os.path.normcase(root.name) for root in roots if root.parent == parent and root != parent}

        def display(name: str, text: str) -> str:
            if exact and os.path.normcase(name) in exact:
                return self._tool.display_path(Path(text))
            name = name.replace("\\", "/")
            return name if base == "." else base.rstrip("/") + "/" + name

        return display

    def _can_descend(self, depth: int) -> bool:
        return self._request.recursive and (not self._request.max_depth or depth < self._request.max_depth)

    def next_visible(self, *, deadline: float | None) -> tuple[Path, bool] | None:
        policy = self._tool.path_access_policy
        discovery = self._file_filter is not None
        if self._yielded is not None:
            # 再次取下一项说明上一项已被调用方消费。
            self._consume(self._yielded)
            self._yielded = None
        while self._pending:
            if discovery:
                if self._discovery_stop(self._pending[0], deadline):
                    self.scan_incomplete = True
                    return None
            elif deadline is not None and time.monotonic() >= deadline:
                self.scan_incomplete = True
                self.limit_reason = "time_limit"
                return None
            node = heapq.heappop(self._pending)
            if node.scan_directory:
                self._children(node)
                if discovery:
                    self._consume(node.key)
                continue
            self._visited += 1
            if self._visited % self._CANCELLATION_CHECK_ENTRIES == 0:
                raise_if_cancelled()

            item = Path(node.key[1])
            run_id = _internal_agent_status_run_id(item, include_agent_directory=True)
            if discovery:
                safe = None if run_id else _safe_discovery_path(
                    self._tool, item, root=self._target, include_ignored=self._request.include_ignored,
                    ignored_names=_COMMON_FILE_DISCOVERY_IGNORES,
                )
                if safe is not None:
                    if node.is_dir:
                        self._schedule_descent(node.key[1], depth=node.depth, identity=node.identity)
                    elif node.is_file and (self._after_key is None or node.key > self._after_key):
                        self._yielded = node.key
                        return item, False
                self._consume(node.key)
                continue
            if run_id:
                continue
            resolved = item if node.resolved_directory is None else node.resolved_directory / item.name
            if node.is_reparse_point:
                try:
                    resolved = resolved.resolve(strict=False)
                except (OSError, RuntimeError, ValueError):
                    continue
            if node.is_symlink:
                managed = policy.host_managed_store(item) is not None
            else:
                managed = policy.is_host_managed_store_resolved(resolved)
            if node.is_dir and self._can_descend(node.depth) and (
                not managed or policy.is_admin_readable_service_log_ancestor(resolved)
            ):
                self._schedule_descent(
                    node.key[1], depth=node.depth, resolved_directory=resolved if resolved != item else None,
                    identity=node.identity,
                )
            if run_id is not None or managed or (self._after_key is not None and node.key <= self._after_key):
                continue
            is_dir = node.is_dir or (node.is_symlink and item.is_dir())
            is_file = node.is_file or (
                node.is_symlink and not is_dir and not self._request.include_files and item.is_file()
            )
            if self._tool._list_item_visible(item, is_dir=is_dir, is_file=is_file, request=self._request):
                return item, is_dir
        return None

    def _children(self, marker: _ListWalkNode) -> None:
        raise_if_cancelled()
        directory = marker.scan_directory
        # 递归前重查目录是否被替换为链接，与原来的 os.walk 不跟随链接一致。
        if marker.depth and os.path.islink(directory):
            return
        prefix = directory.rstrip("/") + "/"
        folded_prefix = prefix.lower()
        depth = marker.depth + 1
        can_descend = self._can_descend(depth)
        # 列表的类型与 glob 筛选在选取时作用于叶：既不会输出也不会下钻的条目不占批次名额，
        # 稀疏或零命中的平铺页因此只需一次按宽度的枚举。链接的类型未知，只按 glob 预筛，出队时再精确判定。
        filter_leaves = self._file_filter is None and bool(
            self._request.file_glob or not self._request.include_dirs or not self._request.include_files
        )
        leaf_display = self._leaf_display(directory) if filter_leaves and self._request.file_glob else None
        cursor = self._after_key
        batch_after = marker.key if marker.resume_scan else None
        accepted = 0

        def candidates(entries: Iterator[os.DirEntry[str]]) -> Iterator[_ListWalkNode]:
            nonlocal accepted
            for index, entry in enumerate(entries):
                if index % self._CANCELLATION_CHECK_ENTRIES == 0:
                    raise_if_cancelled()
                # 跳过、筛掉的条目同样计入文件工作量，稀疏或零命中遍历不能绕过预算。
                self.examined += 1
                name = entry.name
                key = (folded_prefix + name.lower(), prefix + name)
                if batch_after is not None and key <= batch_after:
                    continue
                follows_cursor = cursor is None or key > cursor
                if not follows_cursor:
                    descent_prefix = key[0] + "/"
                    if not can_descend or (descent_prefix < cursor[0] and not cursor[0].startswith(descent_prefix)):
                        continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if not follows_cursor and not is_dir:
                    continue
                if not self._request.include_ignored and name in _COMMON_FILE_DISCOVERY_IGNORES:
                    # 非递归原来按名称跳过，递归原来只剪掉目录（含指向目录的链接）。
                    if not self._request.recursive or is_dir or entry.is_dir():
                        continue
                is_symlink = entry.is_symlink()
                if self._file_filter is not None:
                    if is_symlink or (not is_dir and not self._file_filter(key[1], name)):
                        continue
                is_file = (
                    (self._file_filter is not None or not self._request.include_files)
                    and not is_symlink and not is_dir and entry.is_file(follow_symlinks=False)
                )
                # Windows 的目录联接点不一定是符号链接。读取 DirEntry 的重解析属性，
                # 只为这类条目解析真实路径，避免对子树按联接点的显示路径误判托管区。
                is_reparse_point = os.name == "nt" and not is_symlink and bool(
                    entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                )
                if self._file_filter is not None and (is_reparse_point or not (is_dir or is_file)):
                    continue
                if filter_leaves and not (is_dir and can_descend) and not self._tool._list_item_visible(
                    Path(key[1]), is_dir=is_dir, is_file=is_file, request=self._request,
                    display=leaf_display(name, key[1]) if leaf_display is not None else None,
                ):
                    continue
                accepted += 1
                yield _ListWalkNode(
                    key, "", depth, is_dir, is_symlink, is_file,
                    resolved_directory=marker.resolved_directory, is_reparse_point=is_reparse_point,
                )

        dir_fd: int | None = None
        try:
            # 下钻目录必须仍是父目录选取时记录的同一目录；根目录首轮选取记录身份，供其续扫批次比对。
            dir_fd = _open_anchored_dir(Path(directory), self._tool.granted_external_roots, parent=False)
            if dir_fd is not None:
                opened = os.fstat(dir_fd)
                identity: tuple[int, int] | None = (opened.st_dev, opened.st_ino)
                opened_location = directory_real_path(dir_fd)
            else:
                identity = _directory_identity(directory)
                opened_location = None
            expected = identity if marker.depth == 0 and marker.identity is None else marker.identity
            if identity is None or identity != expected:
                raise NoFollowPathError("listed directory changed before enumeration")
            with os.scandir(dir_fd if dir_fd is not None else directory) as entries:
                batch = heapq.nsmallest(self._MAX_BATCH_ENTRIES, candidates(entries))
            batch = [_bind_directory_identity(child, dir_fd) if child.is_dir and can_descend else child for child in batch]
            changed = (opened_location is not None and directory_real_path(dir_fd) != opened_location
                       if dir_fd is not None else _directory_identity(directory) != identity)
            if changed:
                raise NoFollowPathError("listed directory changed during enumeration")
        except OSError:
            if marker.depth == 0 or not self._request.recursive or self._file_filter is not None:
                raise
            return  # 保留递归枚举跳过不可读、消失或已被替换目录的行为。
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        raise_if_cancelled()
        for child in batch:
            heapq.heappush(self._pending, child)
        if accepted > len(batch):
            # 同键的真实条目先出队。下一批只选位于该键之后的同层条目。
            heapq.heappush(self._pending, marker._replace(key=batch[-1].key, resume_scan=True, identity=identity))


def _offset_page_window(request: _OffsetPageWindowRequest) -> dict[str, int | bool | str]:
    next_offset = request.offset + request.returned if request.has_more else 0
    return {
        "kind": "offset_page",
        "tool": request.tool,
        "source_path": request.source_path,
        "offset": request.offset,
        "limit": request.limit,
        "returned": request.returned,
        "next_offset": next_offset,
        "complete": not request.has_more,
    }


def build_list_files_model_spec() -> ToolModelSpec:
    details = _list_files_parameter_details()
    return ToolModelSpec(
        name="list_files",
        description=_LIST_FILES_DESCRIPTION_BASE + _LIST_FILES_FULL_NOTE,
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": details["path"]},
                "recursive": {"type": "boolean", "description": details["recursive"]},
                "limit": {"type": "integer", "minimum": 1, "description": details["limit"]},
                "offset": {"type": "integer", "minimum": 0, "description": details["offset"]},
                "after_entry": {"type": "string", "description": details["after_entry"]},
                "max_depth": {"type": "integer", "minimum": 0, "description": details["max_depth"]},
                "file_glob": {"type": "string", "description": details["file_glob"]},
                "include_dirs": {"type": "boolean", "description": details["include_dirs"]},
                "include_files": {"type": "boolean", "description": details["include_files"]},
                "include_ignored": {"type": "boolean", "description": details["include_ignored"]},
            },
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="filesystem",
            use_cases=(
                "刚接手一个项目，先看看目录树大概长什么样",
                "不知道文件放在哪，先按目录层级摸排",
            ),
            avoid_when=("已经知道目标文件路径时，别用它兜圈子，直接 read_file 更快",),
            keywords=("目录", "文件树", "结构", "项目结构", "列文件", "list", "tree"),
            examples=(
                '{"tool": "list_files", "path": "."}',
                '{"tool": "list_files", "path": "agent_py_agent/agent", "recursive": true, "limit": 50, "offset": 0}',
                '{"tool": "list_files", "path": ".", "recursive": true, "limit": 50, "after_entry": "src/main.py"}',
            ),
        ),
    )


def _list_files_parameter_details() -> dict[str, str]:
    return {
        "path": "目录，默认工作区根",
        "recursive": "递归列出子目录",
        "limit": "每页条数",
        "offset": "游标后再跳过的条数",
        "after_entry": "保留筛选条件，传 next_after_entry 或相对、绝对路径",
        "max_depth": "递归深度，1 只列一层",
        "file_glob": "匹配文件名或相对路径，如 *.py",
        "include_dirs": "包含目录，默认是",
        "include_files": "包含文件，默认是",
        "include_ignored": "包含忽略目录。省略时仅在指定 file_glob 且零命中时补查，false 强制排除",
    }


__all__ = ["ListFilesTool"]
