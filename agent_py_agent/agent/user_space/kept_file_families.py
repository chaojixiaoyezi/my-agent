"""由数据库保管的小文件登记表。

每一类登记相对目录、文件名后缀、归属范围（user / gateway）以及允许互相改名的状态组。
未登记的路径完全不受影响。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

KeptScope = Literal["user", "gateway"]


@dataclass(frozen=True, slots=True)
class KeptFileFamily:
    name: str
    scope: KeptScope
    relative_dir: tuple[str, ...]
    filename_suffix: str
    move_group: str | None = None

    def __post_init__(self) -> None:
        if not self.name or self.scope not in ("user", "gateway"):
            raise ValueError("KEPT_FAMILY_INVALID_SCOPE")
        if not self.relative_dir or any(not part or part in (".", "..") for part in self.relative_dir):
            raise ValueError("KEPT_FAMILY_INVALID_DIR")
        if not self.filename_suffix or "/" in self.filename_suffix or "\\" in self.filename_suffix:
            raise ValueError("KEPT_FAMILY_INVALID_SUFFIX")

    def matches_name(self, name: str) -> bool:
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            return False
        if name.endswith(".lock") or name.endswith(".tmp"):
            return False
        return name.endswith(self.filename_suffix) and len(name) > len(self.filename_suffix)


@dataclass(frozen=True, slots=True)
class KeptFileRef:
    root: Path
    family: KeptFileFamily
    key: str


_DEFAULT_FAMILIES: tuple[KeptFileFamily, ...] = (
    KeptFileFamily(
        name="gateway_input_receipt",
        scope="gateway",
        relative_dir=("input_receipts",),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_terminal_complete",
        scope="gateway",
        relative_dir=("projection_state", "terminal_complete"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_response",
        scope="gateway",
        relative_dir=("responses",),
        filename_suffix=".json",
        move_group=None,
    ),
)

FAMILIES: Mapping[str, KeptFileFamily] = MappingProxyType({
    family.name: family for family in _DEFAULT_FAMILIES
})


def db_filename_for_scope(scope: KeptScope) -> str:
    if scope == "gateway":
        return "gateway_state.sqlite3"
    if scope == "user":
        return "owner_state.sqlite3"
    raise ValueError(f"unsupported kept_files scope: {scope}")


def families_for_scope(
    scope: KeptScope,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[KeptFileFamily, ...]:
    return tuple(family for family in families.values() if family.scope == scope)


def resolve_kept_path(
    path: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef | None:
    """纯路径分量匹配，不做任何文件系统系统调用。"""
    parts = path.parts
    if len(parts) < 3 or ".." in parts:
        return None
    name = parts[-1]
    if not name or name.startswith(".") or name.endswith(".lock") or name.endswith(".tmp"):
        return None
    for family in families.values():
        rel = family.relative_dir
        depth = len(rel)
        if (
            len(parts) > depth + 1
            and parts[-(depth + 1):-1] == rel
            and family.matches_name(name)
        ):
            root = Path(*parts[:-(depth + 1)])
            return KeptFileRef(root=root, family=family, key=name)
    return None


def resolve_kept_dir(
    directory: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[Path, KeptFileFamily] | None:
    """纯路径分量匹配目录，不做任何文件系统系统调用。"""
    parts = directory.parts
    if len(parts) < 2 or ".." in parts:
        return None
    for family in families.values():
        rel = family.relative_dir
        depth = len(rel)
        if len(parts) > depth and parts[-depth:] == rel:
            root = Path(*parts[:-depth])
            return root, family
    return None
