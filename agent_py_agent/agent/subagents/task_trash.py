
from __future__ import annotations

"""Task-local trash manager for subagent workspaces.

回收站清单落盘走 append_private_text（pw2）：0600 文件、0700 目录。
"""

import errno
import json
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..common.json_io import append_private_text
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_private_regular,
    private_directory,
    resolve_folder,
    resolve_owner_path,
)
from ..path_access_policy import NAME_ONLY, holds_host_files, owner_home_by_layout


@dataclass(frozen=True)
class TaskTrashMoveRequest:
    task_dir: str | Path
    source_path: str | Path
    allowed_roots: list[str | Path] = field(default_factory=list)
    reason: str = ""
    actor_run_id: str = ""
    trash_dir: str | Path = ""


@dataclass
class TaskTrashMoveResult:
    moved: bool
    source: str
    destination: str = ""
    manifest_ref: str = ""
    reason: str = ""
    blockers: list[str] = field(default_factory=list)


def ensure_task_trash(task_dir: str | Path, trash_dir: str | Path = "") -> Path:
    task = resolve_owner_path(Path(task_dir).expanduser())
    trash = _resolve_trash_dir(task, trash_dir)
    # 目录缺失时逐级按 0700 新建（pbfix 2026-10-04：统一走 nofollow_fs.ensure_private_dir；已存在的目录一律不动）。
    ensure_private_dir(trash)
    # 从个人目录逐级打开：回收站被换成指向别处的链接时在这里报错，不会在那头留下清单。
    os.close(open_private_regular(trash / "manifest.jsonl", os.O_WRONLY | os.O_CREAT))
    return trash


def move_to_task_trash(request: TaskTrashMoveRequest) -> TaskTrashMoveResult:
    try:
        asked = Path(request.task_dir).expanduser()
        task = resolve_owner_path(asked)
        trash = ensure_task_trash(task, request.trash_dir)
        source = resolve_folder(task / Path(request.source_path).expanduser())
        blockers = _move_blockers(task, trash, source, request.allowed_roots)
        if blockers:
            return TaskTrashMoveResult(False, str(source), reason=blockers[0], blockers=blockers)
        # 宿主亲手搬，不经过命令沙箱：沙箱里动不了的位置，这里同样不替它动。
        home = owner_home_by_layout(asked.absolute())
        if home is not None and holds_host_files(source, home.resolve()):
            return TaskTrashMoveResult(False, str(source), blockers=["kept_by_host"],
                                       reason=f"这里有由系统保管的文件，没有移动任何东西，请只删自己的文件：{source}")
        destination = _unique_destination(trash, source)
        _move_between_open_folders(source, destination)
    except NoFollowPathError as exc:
        return TaskTrashMoveResult(False, str(request.source_path), reason=str(exc), blockers=["path_leaves_owner_folder"])
    result = TaskTrashMoveResult(
        moved=True,
        source=str(source),
        destination=str(destination),
        manifest_ref=str(trash / "manifest.jsonl"),
        reason=request.reason or "moved_to_task_trash",
    )
    _append_manifest(trash / "manifest.jsonl", result, request.actor_run_id)
    return result


# LLM: 任务目录和授权目录里的文件夹，命令都能随时换成链接，按名字移动会把东西送进别人的目录，或把别人的文件搬走。
#   两头先打开文件夹、核对它就是刚才判过的那一个，再只在这两个句柄之间改名；授权目录在另一块盘上时，沿同两个句柄复制后删除。
# 函数用途: 把判过的文件或文件夹移进回收站。
def _move_between_open_folders(source: Path, destination: Path) -> None:
    with private_directory(source.parent) as here, private_directory(destination.parent) as there:
        if here is not None and (source.parent.resolve() != source.parent
                                 or not os.path.samestat(os.fstat(here), source.parent.stat())):
            raise NoFollowPathError(f"要回收的文件所在文件夹刚被换掉，没有移动任何文件：{source}")
        try:
            os.rename(source if here is None else source.name, destination if there is None else destination.name,
                      src_dir_fd=here, dst_dir_fd=there)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            shutil.move(_through(here, source), _through(there, destination))


def _through(folder: int | None, path: Path) -> str:
    return f"/proc/self/fd/{folder}/{path.name}" if NAME_ONLY else str(path)


def _move_blockers(task: Path, trash: Path, source: Path, allowed_roots: list[str | Path]) -> list[str]:
    if not os.path.lexists(source):
        return ["source_missing"]
    if source == task:
        return ["cannot_trash_task_dir"]
    if source == trash or _is_relative_to(source, trash):
        return ["source_already_in_trash"]
    roots = _allowed_roots(task, allowed_roots)
    if not any(_is_relative_to(source, root) for root in roots):
        return ["source_outside_allowed_roots"]
    return []


def _resolve_trash_dir(task: Path, trash_dir: str | Path) -> Path:
    if not str(trash_dir or "").strip():
        return task / "trash"
    candidate = Path(trash_dir).expanduser()
    path = candidate.resolve() if candidate.is_absolute() else (task / candidate).resolve()
    return path if _is_relative_to(path, task) else task / "trash"


def _allowed_roots(task: Path, roots: list[str | Path]) -> list[Path]:
    resolved = []
    for raw in roots:
        # 授权写的是个人目录里的文件夹，就不能被换成指向别处的链接；授权的外部目录照旧。
        resolved.append(resolve_owner_path(task / Path(raw).expanduser()))
    return resolved or [task]


def _unique_destination(trash: Path, source: Path) -> Path:
    stem = f"{int(time.time() * 1000)}_{source.name}"
    destination = trash / stem
    counter = 1
    while os.path.lexists(destination):
        destination = trash / f"{stem}_{counter}"
        counter += 1
    return destination


# LLM: 回收站清单是宿主运行数据：私有追加（0600/0700）；记录里补 actor_run_id 与 created_at，格式不变。
# 函数用途: 把一次移入回收站的结果追加进 manifest.jsonl。
def _append_manifest(manifest: Path, result: TaskTrashMoveResult, actor_run_id: str) -> None:
    record = asdict(result)
    record["actor_run_id"] = actor_run_id
    record["created_at"] = time.time()
    append_private_text(manifest, json.dumps(record, ensure_ascii=False) + "\n")


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
