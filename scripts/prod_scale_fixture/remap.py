"""放大同一生产数据的独立历史分区。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

_CREDENTIAL = re.compile(
    r"(^|_)(?:password|secret|credentials|token|api_key|private_key|authorization|cookie)(?:_|$)",
    re.IGNORECASE,
)
# 这些全局身份/运行类型继续属于原来的 owner 与渠道。
_KEEP_IDS = frozenset({
    "owner_id", "user_id", "provider_id", "actor_id", "profile_id", "chat_id", "model_id", "channel_id",
    "holder_id", "backend_id", "job_status", "id_kind", "event_type", "source_type",
})
_KEY = re.compile(r"(?:^id$|_id$|_ids$|_key$|^(?:canonical_scope|directory_id|opaque_id|lease_id|task_identity)$)")
_HEX = re.compile(r"(?<![A-Za-z0-9])[0-9a-f]{24}(?![A-Za-z0-9])")
_DATE = re.compile(r"^(?:\d{4}-\d\d(?:-\d\d)?|-\d\d)$")
_SCOPE_FIELDS = frozenset({"actor", "owner", "creator", "request_owner", "host_request_owner.v1"})
_ACTIVE = frozenset({
    "", "active", "pending", "queued", "ready", "running", "in_progress", "processing", "created", "starting",
    "staging", "claimed", "executing", "in_flight", "waiting", "blocked", "submitted", "dispatching",
    "reserved", "retry", "retrying", "dispatch_admitted", "awaiting", "paused", "enabled", "sleeping",
})


def identity(value, replica: int):
    if not replica or value in ("", None):
        return value
    if not isinstance(value, str):
        return value
    if len(value) == 24 and _HEX.fullmatch(value):
        return hashlib.sha256(f"{replica}:{value}".encode()).hexdigest()[:24]
    suffix = f"-scale{replica + 1}"
    if len(value) + len(suffix) > 128:
        return hashlib.sha256(value.encode()).hexdigest() + suffix
    return value + suffix


def is_identity(key: str) -> bool:
    return key not in _KEEP_IDS and _KEY.search(key) is not None


def terminal(value: str, replacement: str) -> str:
    if isinstance(value, str) and value.lower() in _ACTIVE:
        return replacement
    return value


class Remap:
    def __init__(self, origin: Path, output: Path):
        self.origin = origin
        self.output = output

    def file_name(self, name: str, replica: int) -> str:
        if not replica or _DATE.fullmatch(name):
            return name
        if name.startswith("history-") and name.endswith(".jsonl"):
            # 归档 history 的文件名包含独立的来源标签和原 byte 范围。
            prefix, tag, rest = name.split("-", 2)
            new_tag = hashlib.sha256(f"{replica}:{tag}".encode()).hexdigest()[:12]
            return f"{prefix}-{new_tag}-{rest}"
        stem, sep, extension = name.partition(".")
        return identity(stem, replica) + sep + extension

    def file_parts(self, family: str, parts: tuple[str, ...], replica: int) -> tuple[str, ...]:
        if not parts or not replica:
            return parts
        if family == "files" and len(parts) == 2 and parts[1].endswith(".txt") and re.fullmatch(r"[0-9a-f]{2}", parts[0]):
            leaf = self.file_name(parts[1], replica)
            return hashlib.sha256(leaf.removesuffix(".txt").encode()).hexdigest()[:2], leaf
        if family in {"tasks", "runs"}:
            index = next((i for i, part in enumerate(parts) if not _DATE.fullmatch(part) and part != "archive"), None)
        elif family == "events-daily" and _DATE.fullmatch(parts[-1].split(".")[0]):
            # 日期本身就是事件分段的查找键，由调用方在同一分段扩行。
            index = None
        else:
            index = len(parts) - 1
        if index is None:
            return parts
        return (*parts[:index], self.file_name(parts[index], replica), *parts[index + 1:])

    def path(self, value: str, replica: int) -> str:
        if not value:
            return value
        path = PurePosixPath(value)
        if path.is_absolute():
            parts = None
            for origin in (self.origin, Path.home() / ".my-agent"):
                try:
                    parts = path.relative_to(origin).parts
                    break
                except ValueError:
                    continue
            if parts is None or ".." in parts:
                return str(self.output / ".quarantined-external-paths" / hashlib.sha256(f"{replica}:{value}".encode()).hexdigest())
            prefix = self.output
        else:
            parts = path.parts
            if ".." in parts:
                return ".quarantined-external-paths/" + hashlib.sha256(value.encode()).hexdigest()
            prefix = PurePosixPath()
        for i, part in enumerate(parts):
            if part in {"tasks", "runs", "input_receipts", "responses", "files", "messages", "threads"}:
                return str(prefix.joinpath(*parts[:i + 1], *self.file_parts(part, parts[i + 1:], replica)))
        if path.is_absolute() and replica and parts:
            return str(prefix.joinpath(".fixture-historical-roots", str(replica + 1), *parts))
        return str(prefix.joinpath(*parts)) if parts or path.is_absolute() else value

    def document(self, value, replica: int, *, historical: bool = False, key: str = ""):
        if isinstance(value, list):
            return [self.document(item, replica, historical=historical, key=key) for item in value]
        if isinstance(value, dict):
            if key in _SCOPE_FIELDS:
                replica = 0
            return {
                name: self.document(item, replica, historical=historical, key=name)
                for name, item in value.items()
                if not _CREDENTIAL.search(name)
            }
        if isinstance(value, str):
            if historical and key == "status":
                return terminal(value, "cancelled")
            if is_identity(key):
                return identity(value, replica)
            if key.endswith(("_path", "_root", "_roots", "_file")) or key in {"path", "content_ref", "workspace", "cwd", "workdir", "work_dir"}:
                return self.path(value, replica)
        if historical and key in {"dispatch_admitted", "enabled"}:
            return False
        if historical and key in {"runner_pid", "holder_pid", "lease_until", "claim_expires_at"}:
            return 0
        return value

    def encode(self, value: str, replica: int, *, historical: bool = False):
        if not value or value in ("{}", "[]", "null"):
            return value
        try:
            row = json.loads(value)
        except (TypeError, ValueError):
            return value
        return json.dumps(self.document(row, replica, historical=historical), ensure_ascii=False, separators=(",", ":"))
