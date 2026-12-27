"""Authoritative per-invocation workspace selection for registry tools."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Generator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePath

from ..common.nofollow_fs import (
    NoFollowPathError,
    _portable_path,
    _same_identity,
    _supports_dir_fd,
    _validate_relative_parts,
    open_readonly_file_beneath,
)
from ..common.step_looks import step_real_path
from ..path_access_policy import real_path

_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


@dataclass(frozen=True, slots=True)
class WorkspaceRef:
    """受理时的目录身份，只定义相对路径起点。"""

    workspace_ref: str
    root: Path
    root_identity: tuple[int, int]
    roots: tuple[Path, ...] = ()
    root_identities: tuple[tuple[int, int], ...] = ()

    def to_record(self) -> dict[str, object]:
        return {"workspace_ref": self.workspace_ref, "root": str(self.root),
                "root_identity": list(self.root_identity), "roots": [str(root) for root in self.roots],
                "root_identities": [list(value) for value in self.root_identities]}

    def is_current(self) -> bool:
        return self.identity_for(self.root) is not None

    def includes_replaced_root(self, path: Path) -> bool:
        """核对声明路径和逐跳解析所经过的附加根。"""
        roots = set(self.roots) - {self.root}
        if not roots:
            return False
        # 归并声明路径中的 .. 时保留原始前缀，也避免同名替换链接把冻结根带出真实目标。
        normalized = Path(os.path.normpath(path))
        declared_roots = {root for root in roots if path.is_relative_to(root) or normalized.is_relative_to(root)}
        declared_roots.update(_exited_workspace_roots(path, roots - declared_roots))
        if any(self.identity_for(root) is None for root in declared_roots):
            return True
        remaining = {_workspace_path_key(root): root for root in roots - declared_roots}
        try:
            for prefix in _workspace_path_steps(path):
                root = remaining.pop(_workspace_path_key(prefix), None)
                if root is not None and self.identity_for(root) is None:
                    return True
            if remaining:
                # 保留系统对最终名称的归一，例如 Windows 的短文件名。
                target = _workspace_path_key(path.resolve(strict=False))
                return any(
                    target.is_relative_to(key) and self.identity_for(root) is None
                    for key, root in remaining.items()
                )
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"目标路径解析失败（{type(exc).__name__}），请检查路径是否有效。") from exc
        return False

    def identity_for(self, root: Path) -> tuple[int, int] | None:
        expected = self.root_identity if root == self.root else dict(zip(self.roots, self.root_identities)).get(root)
        if expected is None:
            return None
        try:
            info = root.lstat()
            return expected if (info.st_dev, info.st_ino) == expected else None
        except (OSError, ValueError):
            return None


def _workspace_path_key(path: PurePath) -> PurePath:
    if path.anchor == "//":
        return path.with_segments("/", *path.parts[1:])
    # Windows readlink 可能返回扩展盘符或 UNC 名称。仅比较时统一名称，实际 I/O 保留原路径。
    drive = path.drive
    if not drive.startswith("\\\\?\\"):
        return path
    drive = drive[4:]
    if drive[:4].lower() == "unc\\":
        drive = "\\\\" + drive[4:]
    elif len(drive) != 2 or drive[1] != ":":
        return path
    return path.with_segments(drive + path.root, *path.parts[1:])


def _workspace_path_steps(path: Path) -> Generator[Path]:
    active_links: set[PurePath] = set()
    max_hops = 40
    hops = 0

    def walk(parent: Path, parts: tuple[str, ...]) -> Generator[Path, None, Path]:
        nonlocal hops
        for part in parts:
            if part == "..":
                parent = parent.parent
                continue
            node = parent / part
            yield node
            try:
                info = node.lstat()
            except (FileNotFoundError, NotADirectoryError):
                # 新文件或目录尚未创建时，仍要检查后续 .. 到达的现有根。
                parent = node
                continue
            if not stat.S_ISLNK(info.st_mode) and getattr(info, "st_reparse_tag", 0) != _JUNCTION_REPARSE_TAG:
                parent = node
                continue
            key = _workspace_path_key(node)
            hops += 1
            if key in active_links or hops > max_hops:
                raise OSError(errno.ELOOP, "符号链接循环或跳数超限", node)
            # 只记录尚在展开的链接，允许原路径在链接解析结束后再次经过同一个别名。
            active_links.add(key)
            target = node.readlink()
            if target.anchor:
                absolute = (parent / target).absolute()
                anchor = Path(absolute.anchor)
                yield anchor
                parent = yield from walk(anchor, absolute.parts[1:])
            else:
                parent = yield from walk(parent, target.parts)
            active_links.remove(key)
        return parent

    absolute = path.absolute()
    anchor = Path(absolute.anchor)
    yield anchor
    yield from walk(anchor, absolute.parts[1:])


def _exited_workspace_roots(path: Path, roots: set[Path]) -> set[Path]:
    """找出声明路径在归并 .. 时离开的冻结根，不访问文件系统。"""
    parts = path.parts
    if not roots or ".." not in parts or not path.is_absolute():
        return set()
    known = {tuple(map(os.path.normcase, root.parts)): root for root in roots}
    depths = {len(key) for key in known}
    prefix = [os.path.normcase(path.anchor)]
    exited: set[Path] = set()
    for part in parts[1:]:
        if part != "..":
            prefix.append(os.path.normcase(part))
        elif len(prefix) > 1:
            # 路径离开此目录时才弹出它，仍保留的前缀已由最终词法路径核对。
            if len(prefix) in depths and (root := known.get(tuple(prefix))) is not None:
                exited.add(root)
            prefix.pop()
    return exited


def _workspace_id(root: Path, identity: tuple[int, int]) -> str:
    return sha256(f"{root}\0{identity[0]}\0{identity[1]}".encode()).hexdigest()


def freeze_workspace_ref(root: object, *, roots=()) -> WorkspaceRef | None:
    if not isinstance(root, (str, Path)) or not str(root).strip():
        return None
    try:
        path = step_real_path(Path(root).expanduser(), strict=True)
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    identity = info.st_dev, info.st_ino
    selected = [path]
    identities = [identity]
    for value in roots:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            continue
        try:
            candidate = step_real_path(Path(value).expanduser(), strict=True)
            if candidate not in selected and candidate.is_dir():
                candidate_info = candidate.stat()
                selected.append(candidate)
                identities.append((candidate_info.st_dev, candidate_info.st_ino))
        except (OSError, RuntimeError, ValueError):
            continue
    return WorkspaceRef(_workspace_id(path, identity), path, identity, tuple(selected), tuple(identities))


def read_workspace_ref(record: object) -> WorkspaceRef | None:
    if not isinstance(record, dict):
        return None
    root, identity = record.get("root"), record.get("root_identity")
    roots = record.get("roots", ())
    stamps = record.get("root_identities", ())
    if (not isinstance(root, str) or not Path(root).is_absolute()
            or not isinstance(identity, (list, tuple)) or len(identity) != 2
            or any(type(value) is not int or value < 0 for value in identity)
            or not isinstance(roots, (list, tuple))
            or any(not isinstance(value, str) or not Path(value).is_absolute() for value in roots)
            or not isinstance(stamps, (tuple, list)) or (stamps and len(stamps) != len(roots))
            or any(not isinstance(stamp, (list, tuple)) or len(stamp) != 2
                   or any(type(value) is not int or value < 0 for value in stamp) for stamp in stamps)):
        return None
    path = Path(root)
    stamped = identity[0], identity[1]
    token = _workspace_id(path, stamped)
    if record.get("workspace_ref") != token:
        return None
    return WorkspaceRef(token, path, stamped, tuple(map(Path, roots)), tuple((stamp[0], stamp[1]) for stamp in stamps))


def workspace_ref_from_boundary(boundary: object) -> WorkspaceRef | None:
    return read_workspace_ref(boundary.get("workspace_ref")) if isinstance(boundary, dict) else None


def open_workspace_delivery_file(root: Path, parts: tuple[str, ...]) -> int:
    """以原受管文件规则打开普通文件，调用者负责关闭描述符。"""
    if _supports_dir_fd():
        return open_readonly_file_beneath(root, parts)
    _validate_relative_parts(parts)
    target = _portable_path(root, parts, create=False)
    before = target.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise NoFollowPathError("managed file is not regular")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        after = os.fstat(descriptor)
        if not _same_identity(before, after) or not stat.S_ISREG(after.st_mode) or after.st_nlink != 1:
            raise NoFollowPathError("managed file identity changed")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise

# LLM: 会话运行时 keeps the user/project cwd separate from rollout/task state.  A
# hidden task_root is bookkeeping and must never replace the cwd merely because
# a write boundary exists.  Only an explicit host-authored execution_cwd may
# override the registry root; model payloads and goal prose never participate.
# 模块用途: 为一次工具调用选择用户可见的真实工作目录，避免内部任务台账目录冒充项目目录。


# LLM: Keep this resolver independent from task_root/allowed_write_roots.  Those
# fields constrain persistence and writes; they do not define relative-path
# semantics.  Callers that really need another cwd must provide execution_cwd.
# 函数用途: 返回当前工具调用的工作目录；默认沿用启动 Agent 时确定的项目目录。
def effective_registry_cwd(
    workspace_root: Path,
    write_boundary: dict[str, object] | None,
) -> Path:
    """Return the one trusted cwd for this registry invocation."""

    frozen = workspace_ref_from_boundary(write_boundary)
    if frozen is not None:
        return frozen.root
    boundary = write_boundary if isinstance(write_boundary, dict) else {}
    raw_execution_cwd = str(boundary.get("execution_cwd") or "").strip()
    if raw_execution_cwd:
        try:
            return real_path(Path(raw_execution_cwd).expanduser())
        except (OSError, RuntimeError, ValueError):
            # keep: 显式目录无法解析时仍用宿主工作区。
            return real_path(Path(workspace_root).expanduser())
    return real_path(Path(workspace_root).expanduser())
