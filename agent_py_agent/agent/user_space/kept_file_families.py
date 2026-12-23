"""由数据库保管的小文件登记表。

每一类登记相对目录（允许含 '*' 单段通配）、文件名后缀或精确文件名、归属范围（user / gateway）
以及允许互相改名的状态组。未登记的路径完全不受影响。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

KeptScope = Literal["user", "gateway"]


def _valid_dir_segment(part: str) -> bool:
    return bool(part) and part not in (".", "..") and "/" not in part and "\\" not in part


def _valid_wildcard_value(part: str) -> bool:
    return _valid_dir_segment(part) and part != "*" and not part.startswith(".")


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
        if not self.relative_dir or any(not _valid_dir_segment(part) for part in self.relative_dir):
            raise ValueError("KEPT_FAMILY_INVALID_DIR")
        if not self.filename_suffix or "/" in self.filename_suffix or "\\" in self.filename_suffix:
            raise ValueError("KEPT_FAMILY_INVALID_SUFFIX")

    @property
    def wildcard_count(self) -> int:
        return sum(1 for part in self.relative_dir if part == "*")

    def matches_name(self, name: str) -> bool:
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            return False
        if name.endswith(".lock") or name.endswith(".tmp"):
            return False
        if self.filename_suffix.startswith("."):
            return name.endswith(self.filename_suffix) and len(name) > len(self.filename_suffix)
        return name == self.filename_suffix

    def match_dir_parts(self, dir_parts: tuple[str, ...]) -> tuple[str, ...] | None:
        if len(dir_parts) != len(self.relative_dir):
            return None
        wildcards: list[str] = []
        for actual, expected in zip(dir_parts, self.relative_dir):
            if expected == "*":
                if not _valid_wildcard_value(actual):
                    return None
                wildcards.append(actual)
            elif actual != expected:
                return None
        return tuple(wildcards)

    def materialize_relative_path(self, key: str) -> tuple[str, ...]:
        segments = tuple(key.split("/"))
        expected_wildcards = self.wildcard_count
        if len(segments) != expected_wildcards + 1 or any(not _valid_dir_segment(seg) for seg in segments):
            raise ValueError(f"invalid kept key {key!r} for family {self.name}")
        wildcard_iter = iter(segments[:-1])
        resolved_dir = tuple(next(wildcard_iter) if part == "*" else part for part in self.relative_dir)
        return (*resolved_dir, segments[-1])


@dataclass(frozen=True, slots=True)
class KeptFileRef:
    root: Path
    family: KeptFileFamily
    key: str


@dataclass(frozen=True, slots=True)
class KeptDirRef:
    root: Path
    family: KeptFileFamily
    key_prefix: str = ""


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
    KeptFileFamily(
        name="user_context_calibration",
        scope="user",
        relative_dir=("data", "context"),
        filename_suffix="calibration.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_token_ledger",
        scope="user",
        relative_dir=("memory_archive", "tokens"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_guidance_ack_batch",
        scope="user",
        relative_dir=("conversations", "guidance_ack_batches", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_guidance_dedupe",
        scope="user",
        relative_dir=("conversations", "guidance_dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_guidance_input_index",
        scope="user",
        relative_dir=("conversations", "guidance_input_index"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_guidance_submission_batch",
        scope="user",
        relative_dir=("conversations", "guidance_submission_batches", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_guidance_turn_index",
        scope="user",
        relative_dir=("conversations", "guidance_turn_index", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_guidance_ack_batch",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "guidance_ack_batches", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_guidance_dedupe",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "guidance_dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_guidance_input_index",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "guidance_input_index"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_guidance_submission_batch",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "guidance_submission_batches", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_guidance_turn_index",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "guidance_turn_index", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_channel_delivery_pending",
        scope="gateway",
        relative_dir=("channel-delivery", "pending"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_channel_delivery_sent",
        scope="gateway",
        relative_dir=("channel-delivery", "sent"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_channel_ingress_quarantine",
        scope="gateway",
        relative_dir=("channel-delivery", "ingress", "quarantine"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="gateway_channel_ingress_record",
        scope="gateway",
        relative_dir=("channel-delivery", "ingress", "records"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_channel_delivery_pending",
        scope="user",
        relative_dir=("data", "channel-delivery", "pending"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_channel_delivery_sent",
        scope="user",
        relative_dir=("data", "channel-delivery", "sent"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_context_bundle",
        scope="user",
        relative_dir=("memory_archive", "snapshots", "context_bundles", "*"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_runtime_fact_task",
        scope="user",
        relative_dir=("memory_archive", "runtime_facts", "*"),
        filename_suffix="task.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_tool_manifest",
        scope="user",
        relative_dir=("memory_archive", "snapshots", "tool_manifests"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_background_claim",
        scope="user",
        relative_dir=("conversations", "background_claims"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_channel_bindings",
        scope="user",
        relative_dir=("conversations",),
        filename_suffix="channel_bindings.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_session_task",
        scope="user",
        relative_dir=("conversations", "session_tasks"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_session_task_body",
        scope="user",
        relative_dir=("conversations", "session_tasks", "body"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_session_task_dedupe",
        scope="user",
        relative_dir=("conversations", "session_tasks", "dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_session_task_transition",
        scope="user",
        relative_dir=("conversations", "session_tasks", "transitions"),
        filename_suffix=".transition",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_thread",
        scope="user",
        relative_dir=("conversations", "threads"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_thread_transition",
        scope="user",
        relative_dir=("conversations", "threads", "transitions"),
        filename_suffix=".transition",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_conv_user_latest_threads",
        scope="user",
        relative_dir=("conversations",),
        filename_suffix="user_latest_threads.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_background_claim",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "background_claims"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_channel_bindings",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations"),
        filename_suffix="channel_bindings.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_session_task",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "session_tasks"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_session_task_body",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "session_tasks", "body"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_session_task_dedupe",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "session_tasks", "dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_session_task_transition",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "session_tasks", "transitions"),
        filename_suffix=".transition",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_thread",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "threads"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_thread_transition",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "threads", "transitions"),
        filename_suffix=".transition",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_conv_user_latest_threads",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations"),
        filename_suffix="user_latest_threads.json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_wake_dedupe",
        scope="user",
        relative_dir=("conversations", "wake_queue", "dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_wake_handled",
        scope="user",
        relative_dir=("conversations", "wake_queue", "handled"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_wake_normal",
        scope="user",
        relative_dir=("conversations", "wake_queue", "normal"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_wake_urgent",
        scope="user",
        relative_dir=("conversations", "wake_queue", "urgent"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_wake_dedupe",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "wake_queue", "dedupe"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_wake_handled",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "wake_queue", "handled"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_wake_normal",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "wake_queue", "normal"),
        filename_suffix=".json",
        move_group=None,
    ),
    KeptFileFamily(
        name="user_ws_wake_urgent",
        scope="user",
        relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "wake_queue", "urgent"),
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
        return "runtime.db"
    raise ValueError(f"unsupported kept_files scope: {scope}")


def families_for_scope(
    scope: KeptScope,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[KeptFileFamily, ...]:
    return tuple(family for family in families.values() if family.scope == scope)


def extract_user_owner_root(parts: tuple[str, ...]) -> tuple[Path, tuple[str, ...]] | None:
    """纯路径分量识别个人/群组 owner 根，不做任何系统调用。

    匹配：
    - .../owners/local/<name>/<remainder...>
    - .../owners/providers/<channel>/users|groups/<id>/<remainder...>
    """
    total = len(parts)
    for idx in range(total - 2):
        if parts[idx] != "owners":
            continue
        kind = parts[idx + 1]
        if kind == "local" and idx + 3 <= total:
            owner_name = parts[idx + 2]
            if not _valid_wildcard_value(owner_name):
                continue
            return Path(*parts[:idx + 3]), parts[idx + 3:]
        if kind == "providers" and idx + 5 <= total:
            channel = parts[idx + 2]
            bucket = parts[idx + 3]
            owner_id = parts[idx + 4]
            if (
                _valid_wildcard_value(channel)
                and bucket in ("users", "groups")
                and _valid_wildcard_value(owner_id)
            ):
                return Path(*parts[:idx + 5]), parts[idx + 5:]
    return None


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

    user_split = extract_user_owner_root(parts)
    if user_split is not None:
        user_root, remainder = user_split
        if len(remainder) >= 2 and remainder[-1] == name:
            dir_parts = remainder[:-1]
            for family in families.values():
                if family.scope != "user":
                    continue
                wildcards = family.match_dir_parts(dir_parts)
                if wildcards is not None and family.matches_name(name):
                    key = "/".join((*wildcards, name)) if wildcards else name
                    return KeptFileRef(root=user_root, family=family, key=key)

    for family in families.values():
        if family.scope != "gateway":
            continue
        depth = len(family.relative_dir)
        if len(parts) <= depth + 1 or not family.matches_name(name):
            continue
        wildcards = family.match_dir_parts(parts[-(depth + 1):-1])
        if wildcards is not None:
            root = Path(*parts[:-(depth + 1)])
            key = "/".join((*wildcards, name)) if wildcards else name
            return KeptFileRef(root=root, family=family, key=key)
    return None


def resolve_kept_dir_ref(
    directory: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptDirRef | None:
    """纯路径分量匹配目录，支持单层/多层 '*' 通配段，不做任何系统调用。"""
    parts = directory.parts
    if len(parts) < 2 or ".." in parts:
        return None

    user_split = extract_user_owner_root(parts)
    if user_split is not None:
        user_root, remainder = user_split
        if remainder:
            for family in families.values():
                if family.scope != "user":
                    continue
                wildcards = family.match_dir_parts(remainder)
                if wildcards is not None:
                    prefix = ("/".join(wildcards) + "/") if wildcards else ""
                    return KeptDirRef(root=user_root, family=family, key_prefix=prefix)

    for family in families.values():
        if family.scope != "gateway":
            continue
        depth = len(family.relative_dir)
        if len(parts) <= depth:
            continue
        wildcards = family.match_dir_parts(parts[-depth:])
        if wildcards is not None:
            root = Path(*parts[:-depth])
            prefix = ("/".join(wildcards) + "/") if wildcards else ""
            return KeptDirRef(root=root, family=family, key_prefix=prefix)
    return None


def resolve_kept_dir(
    directory: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[Path, KeptFileFamily] | None:
    """纯路径分量匹配目录，不做任何文件系统系统调用。"""
    ref = resolve_kept_dir_ref(directory, families=families)
    if ref is None:
        return None
    return ref.root, ref.family
