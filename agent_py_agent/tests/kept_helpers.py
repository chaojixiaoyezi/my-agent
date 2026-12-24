"""测试里看"由数据库保管的小文件"：和产品走同一个通用层，不自己去磁盘上找。

断言的行为不变，只换读法：`path.read_text()` -> `kept_text(path)`，`path.exists()` -> `kept_exists(path)`，
`sorted(directory.glob("*.json"))` -> `kept_paths(directory, "*.json")`，直接改文件的夹具 -> `put_kept(path, 内容)`。
没有登记的路径照旧读写文件，所以一个用例里两种都有时也能用。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES


def use_every_family(home: Path) -> None:
    """这个人的每一类记录都已经用过一次。一类记录第一次用到时才换进库，那一次目录的代次会变；数“没变就不再读”的用例要从这之后数起。"""
    for family in FAMILIES.values():
        if family.scope == "user" and not kept_files.is_family_marked(home, family):
            kept_files.switch_family(home, family)


def kept_bytes(path: Path) -> bytes:
    return kept_files.read(path) if kept_files.active_ref(path) is not None else path.read_bytes()


def kept_text(path: Path) -> str:
    return kept_bytes(path).decode("utf-8")


def kept_json(path: Path) -> Any:
    return json.loads(kept_text(path))


def kept_exists(path: Path) -> bool:
    return kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()


def kept_paths(directory: Path, pattern: str = "*") -> list[Path]:
    if kept_files.active_dir(directory) is not None:
        return [directory / name for name in kept_files.listing(directory, pattern)]
    return sorted(directory.glob(pattern))


def kept_mtime_ns(path: Path) -> int:
    return kept_files.stat(path).st_mtime_ns if kept_files.active_ref(path) is not None else path.stat().st_mtime_ns


def put_kept(path: Path, content: Any, *, mtime_ns: int | None = None) -> None:
    """像原来的夹具直接写文件那样放一条记录；dict/list 按 JSON 写，bytes/str 原样写（坏内容也能放）。"""
    data = content if isinstance(content, bytes) else (content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)).encode("utf-8")
    if kept_files.active_ref(path) is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return
    kept_files.write(path, data, mtime_ns=mtime_ns)


def drop_kept(path: Path) -> None:
    if kept_files.active_ref(path) is None:
        path.unlink()
        return
    kept_files.remove(path)
