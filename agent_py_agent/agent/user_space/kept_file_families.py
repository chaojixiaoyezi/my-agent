"""由数据库保管的小文件登记表。

每一类登记相对目录（允许含 '*' 单段通配）、文件名后缀或精确文件名、归属范围（user / gateway）
以及允许互相改名的状态组。未登记的路径完全不受影响。
"""
from __future__ import annotations

import json
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

KeptScope = Literal["user", "gateway"]
PendingPredicate = Callable[[bytes, Any, str], int]

# 压过的正文 = 标记 + 十位十进制原文长度 + zlib 数据；长度放在头上，列目录时不解压就能报大小。
_PACKED_MARK = b"\x00kz1"
_PACKED_HEAD = _PACKED_MARK + b"%010d"
_PACKED_DATA_OFFSET_BYTES = len(_PACKED_HEAD % 0)  # measured: 2026-12-24 头固定 14 字节：4 字节标记加 10 位长度


def _always_settled(_body: bytes, _conn: Any, _key: str) -> int:
    return 0


def _always_pending(_body: bytes, _conn: Any, _key: str) -> int:
    return 1


def _is_input_receipt_pending(body: bytes, _conn: Any, _key: str) -> int:
    try:
        payload = json.loads(body)
    except (ValueError, TypeError, UnicodeDecodeError):  # keep: malformed receipt stays pending for recovery
        return 1
    if not isinstance(payload, dict):
        return 1
    if payload.get("state") == "consumed" and not payload.get("reconcile_error"):
        return 0
    return 0 if payload.get("status") in {"delivered", "cancelled", "abandoned", "expired", "failed"} else 1


def _is_terminal_request_pending(_body: bytes, conn: Any, key: str, *, published_marker: Any = None) -> int:
    # 写新一版规范终答须重新核对；只有发表了三份证据的收尾标记才可直接清待办。
    if published_marker is None:
        return 1
    from ..gateway_parts.recovery import _kept_terminal_marker_current

    return int(not (_kept_terminal_marker_current(conn, key, published_marker)
                    and published_marker["capability_closeout_pending"] is False))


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
    is_pending: PendingPredicate = _always_settled
    terminal_marker_settles_canonical: bool = False
    # 大记录压缩后存：正文超出一页，每改一次就要连溢出页、空闲页清单和库头页一起写；压到一页以内只写它自己那一页。
    packed: bool = False

    def __post_init__(self) -> None:
        if not self.name or self.scope not in ("user", "gateway"):
            raise ValueError("KEPT_FAMILY_INVALID_SCOPE")
        if not self.relative_dir or any(not _valid_dir_segment(part) for part in self.relative_dir):
            raise ValueError("KEPT_FAMILY_INVALID_DIR")
        if not self.filename_suffix or "/" in self.filename_suffix or "\\" in self.filename_suffix:
            raise ValueError("KEPT_FAMILY_INVALID_SUFFIX")

    def stored(self, body: bytes) -> bytes:
        """正文在库里的样子；压不小就原样存，恰好以标记开头的也压，读到标记就一定是压过的。"""
        if not self.packed:
            return body
        packed = _PACKED_HEAD % len(body) + zlib.compress(body, 1)
        return packed if len(packed) < len(body) or body.startswith(_PACKED_MARK) else body

    def plain(self, stored: bytes) -> bytes:
        """库里那一栏还原成正文。"""
        if not self.packed or not stored.startswith(_PACKED_MARK):
            return bytes(stored)
        try:
            return zlib.decompress(stored[_PACKED_DATA_OFFSET_BYTES:])
        except zlib.error:  # keep: 坏掉的一条原样交出去，读的人按坏记录处理，跟文件内容坏了一样
            return bytes(stored)

    def size_sql(self, column: str = "body") -> str:
        """正文字节数的 SQL 写法，不解压。"""
        if not self.packed:
            return f"length({column})"
        mark = len(_PACKED_MARK)
        return (f"CASE WHEN substr({column},1,{mark})=X'{_PACKED_MARK.hex()}' "
                f"THEN CAST(substr({column},{mark + 1},{_PACKED_DATA_OFFSET_BYTES - mark}) AS INTEGER) "
                f"ELSE length({column}) END")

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
        is_pending=_is_input_receipt_pending,
    ),
    KeptFileFamily(
        name="gateway_terminal_complete",
        scope="gateway",
        relative_dir=("projection_state", "terminal_complete"),
        filename_suffix=".json",
        move_group=None,
        terminal_marker_settles_canonical=True,
    ),
    KeptFileFamily(
        name="gateway_response",
        scope="gateway",
        relative_dir=("responses",),
        filename_suffix=".json",
        move_group=None,
        packed=True,
    ),
    KeptFileFamily(
        name="gateway_request_pending",
        scope="gateway",
        relative_dir=("requests", "pending"),
        filename_suffix=".json",
        move_group="gateway_request",
        is_pending=_always_pending,
    ),
    KeptFileFamily(
        name="gateway_request_processing",
        scope="gateway",
        relative_dir=("requests", "processing"),
        filename_suffix=".json",
        move_group="gateway_request",
        is_pending=_always_pending,
    ),
    KeptFileFamily(
        name="gateway_request_terminal",
        scope="gateway",
        relative_dir=("requests", "terminal"),
        filename_suffix=".json",
        move_group="gateway_request",
        is_pending=_is_terminal_request_pending,
        packed=True,
    ),
    KeptFileFamily(
        name="gateway_request_done",
        scope="gateway",
        relative_dir=("requests", "done"),
        filename_suffix=".json",
        move_group="gateway_request",
        packed=True,
    ),
    KeptFileFamily(
        name="gateway_request_failed",
        scope="gateway",
        relative_dir=("requests", "failed"),
        filename_suffix=".json",
        move_group="gateway_request",
        packed=True,
    ),
    KeptFileFamily(
        name="gateway_chunk_done",
        scope="gateway",
        relative_dir=("requests", "done"),
        filename_suffix=".chunks.jsonl",
        move_group="gateway_chunk",
    ),
    KeptFileFamily(
        name="gateway_chunk_failed",
        scope="gateway",
        relative_dir=("requests", "failed"),
        filename_suffix=".chunks.jsonl",
        move_group="gateway_chunk",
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
        packed=True,
    ),
    KeptFileFamily(
        name="user_runtime_fact_task",
        scope="user",
        relative_dir=("memory_archive", "runtime_facts", "*"),
        filename_suffix="task.json",
        move_group=None,
        packed=True,
    ),
    KeptFileFamily(
        name="user_tool_manifest",
        scope="user",
        relative_dir=("memory_archive", "snapshots", "tool_manifests"),
        filename_suffix=".json",
        move_group=None,
        packed=True,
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
        packed=True,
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
        packed=True,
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
    path: Path | str,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef | None:
    """纯路径分量匹配，不做任何文件系统系统调用。"""
    if not isinstance(path, Path):
        path = Path(path)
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
            best_user: KeptFileRef | None = None
            for family in families.values():
                if family.scope != "user":
                    continue
                wildcards = family.match_dir_parts(dir_parts)
                if wildcards is not None and family.matches_name(name):
                    if best_user is None or len(family.filename_suffix) > len(best_user.family.filename_suffix):
                        key = "/".join((*wildcards, name)) if wildcards else name
                        best_user = KeptFileRef(root=user_root, family=family, key=key)
            if best_user is not None:
                return best_user

    best_gw: KeptFileRef | None = None
    for family in families.values():
        if family.scope != "gateway":
            continue
        depth = len(family.relative_dir)
        if len(parts) <= depth + 1 or not family.matches_name(name):
            continue
        wildcards = family.match_dir_parts(parts[-(depth + 1):-1])
        if wildcards is not None:
            if best_gw is None or len(family.filename_suffix) > len(best_gw.family.filename_suffix):
                root = Path(*parts[:-(depth + 1)])
                key = "/".join((*wildcards, name)) if wildcards else name
                best_gw = KeptFileRef(root=root, family=family, key=key)
    return best_gw


def resolve_kept_dirs(
    directory: Path | str,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[KeptDirRef, ...] | None:
    """返回匹配同一目录的全部已登记类（如 requests/done 同时含 .json 与 .chunks.jsonl）。"""
    if not isinstance(directory, Path):
        directory = Path(directory)
    parts = directory.parts
    if len(parts) < 2 or ".." in parts:
        return None

    user_split = extract_user_owner_root(parts)
    if user_split is not None:
        user_root, remainder = user_split
        if remainder:
            matched_user: list[KeptDirRef] = []
            for family in families.values():
                if family.scope != "user":
                    continue
                wildcards = family.match_dir_parts(remainder)
                if wildcards is not None:
                    prefix = ("/".join(wildcards) + "/") if wildcards else ""
                    matched_user.append(KeptDirRef(root=user_root, family=family, key_prefix=prefix))
            if matched_user:
                return tuple(matched_user)

    matched_gw: list[KeptDirRef] = []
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
            matched_gw.append(KeptDirRef(root=root, family=family, key_prefix=prefix))
    return tuple(matched_gw) if matched_gw else None


def resolve_kept_dir_ref(
    directory: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptDirRef | None:
    """纯路径分量匹配目录，支持单层/多层 '*' 通配段，不做任何系统调用。"""
    matched = resolve_kept_dirs(directory, families=families)
    return matched[0] if matched else None


def resolve_kept_dir(
    directory: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[Path, KeptFileFamily] | None:
    """纯路径分量匹配目录，不做任何文件系统系统调用。"""
    ref = resolve_kept_dir_ref(directory, families=families)
    if ref is None:
        return None
    return ref.root, ref.family
