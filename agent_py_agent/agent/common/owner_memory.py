"""用户记忆只能由主代理写入。子运行的经验账属于任务交接。"""
from __future__ import annotations

from pathlib import Path

from .home_paths import owner_root_path_fields

MEMORY_WRITE_TOOLS = frozenset({"remember", "update_persona"})
CHILD_MEMORY_WRITE_DENIED = "CHILD_MEMORY_WRITE_DENIED"
CHILD_MEMORY_REFUSAL = "子代理不能写入用户记忆，父级授权也不能开放此权限。本次未写入，请用 record_lesson 把经验交回任务结果，由主代理决定是否记录。"
CHILD_MEMORY_PARENT_NOTICE = "已拒绝该申请，用户记忆写权限不能委派。请让子代理用 record_lesson 交回经验，由主代理查看结果后决定是否记录。"


def _memory_layout() -> dict[str, bool]:
    paths = owner_root_path_fields(Path("."))
    return {
        paths["owner_memory_dir"].name: True,
        "memory_archive": True,
        paths["owner_memory_md"].name: False,
        paths["owner_memory_hot_md"].name: False,
        paths["owner_memory_policy_json"].name: False,
    }


_MEMORY_NAMES = _memory_layout()


def owner_memory_roots(owner: Path) -> dict[Path, bool]:
    """返回规范保护根及其是否为目录，路径缺失时也保留类型。"""
    return {owner / name: directory for name, directory in _MEMORY_NAMES.items()}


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
        *(boundary.get("locked_files") or ()), *(str(path) for path in owner_memory_roots(root)),
    ]))
