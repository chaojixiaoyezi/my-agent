"""文件写入目标与流式正文参数的宿主声明。"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..common.fast_dataclass import fast_frozen


@fast_frozen
@dataclass(frozen=True, slots=True)
class FileWritePolicy:
    path_parameter: str = ""
    patch_parameter: str = ""
    streamed_content_parameter: str = ""

    def __post_init__(self) -> None:
        if bool(self.path_parameter) == bool(self.patch_parameter):
            raise ValueError("file write policy requires exactly one path or patch parameter")
        if self.streamed_content_parameter and not self.path_parameter:
            raise ValueError("streamed file content requires a direct path parameter")
        if self.streamed_content_parameter and self.streamed_content_parameter == self.path_parameter:
            raise ValueError("streamed file content and path require distinct parameters")


# 内置工具声明决定静态工具顺序，并标识由自身写路径门继续复核的工具。
WRITE_FILE_NAME = "write_file"
EDIT_FILE_NAME = "edit_file"
APPLY_PATCH_NAME = "apply_patch"
BUILTIN_FILE_WRITE_POLICIES = MappingProxyType({
    WRITE_FILE_NAME: FileWritePolicy(path_parameter="path", streamed_content_parameter="content"),
    EDIT_FILE_NAME: FileWritePolicy(path_parameter="path"),
    APPLY_PATCH_NAME: FileWritePolicy(patch_parameter="patch"),
})
WRITE_TOOL_ORDER = tuple(BUILTIN_FILE_WRITE_POLICIES)
WRITE_TOOL_NAMES = frozenset(WRITE_TOOL_ORDER)


def file_write_paths(policy: FileWritePolicy | None, params: dict[str, Any]) -> list[str]:
    if policy is None:
        return []
    if policy.path_parameter:
        raw_path = params.get(policy.path_parameter)
        return [str(raw_path)] if raw_path is not None else []
    patch = params.get(policy.patch_parameter)
    return _patch_declared_paths(patch) if isinstance(patch, str) else []


def _patch_declared_paths(patch: str) -> list[str]:
    paths: list[str] = []
    for raw in patch.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        path = _patch_declared_path(raw)
        if path:
            paths.append(path)
    return [path for path in paths if path]


def _patch_declared_path(raw: str) -> str:
    prefixes = (
        "*** Add File: ",
        "*** Update File: ",
        "*** Delete File: ",
        "*** Move to: ",
    )
    for prefix in prefixes:
        if raw.startswith(prefix):
            return raw.removeprefix(prefix).strip()
    return ""
