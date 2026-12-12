"""用户记忆只能由主代理写入。子运行的经验账属于任务交接。"""
from __future__ import annotations

from pathlib import Path

from .home_paths import owner_root_path_fields

MEMORY_WRITE_TOOLS = frozenset({"remember", "update_persona"})
CHILD_MEMORY_WRITE_DENIED = "CHILD_MEMORY_WRITE_DENIED"
CHILD_MEMORY_REFUSAL = "子代理不能写入用户记忆，父级授权也不能开放此权限。本次未写入，请把经验写进任务结果，由主代理决定是否记录。"


def _memory_names() -> tuple[str, ...]:
    paths = owner_root_path_fields(Path("."))
    return (*[paths[key].name for key in (
        "owner_memory_dir", "owner_memory_md", "owner_memory_hot_md", "owner_memory_policy_json",
    )], "memory_archive")


_MEMORY_NAMES = _memory_names()


def owner_memory_target(owner: Path, target: Path) -> bool:
    """只比较规范用户目录下的首段，工程中同名的文件和目录不受影响。"""
    parts = target.parts
    depth = len(owner.parts)
    return (len(parts) > depth and parts[depth].casefold() in _MEMORY_NAMES
            and all(left.casefold() == right.casefold() for left, right in zip(owner.parts, parts)))


def protect_child_memory(boundary: dict, owner: object) -> None:
    if not owner:
        return
    root = Path(str(owner))
    boundary["child_memory_owner"] = str(root)
    # locked_files 同时传到文件写入、工作区和进程沙箱，优先级高于所有更窄的写根。
    boundary["locked_files"] = list(dict.fromkeys([
        *(boundary.get("locked_files") or ()), *(str(root / name) for name in _MEMORY_NAMES),
    ]))
