# LLM: 身份关联仍由原provider索引保存；认证来源的可选姓名只能改展示字段，不得改owner/canonical关联或授予权限。
from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    append_private_text_unlocked,
    locked_json_path,
    runtime_error_report,
)
from ..common.path_segments import safe_path_segment
from .home_layout import MyAgentHomePaths
from .provider_identity_projection import (
    PROVIDER_IDENTITY_MAX_RECORD_BYTES,
    compact_provider_identity_observations,
    provider_identity_row_to_dict,
    read_provider_identity_projection,
    validate_provider_identity_row,
)

if TYPE_CHECKING:
    from .provider_identity_projection import ProviderIdentityProjection


@dataclass(frozen=True)
class ProviderIdentityRecord:
    provider: str
    provider_subject_id: str
    owner_kind: str
    owner_id: str
    canonical_user_id: str = ""
    display_name: str = ""
    owner_home_path: str = ""

    @property
    def owner_home(self) -> Path:
        if self.owner_home_path:
            return Path(self.owner_home_path)
        if self.provider == "local" and self.owner_kind == "main":
            return Path("owners") / "local" / "main"
        bucket = "groups" if self.owner_kind == "group" else "users"
        return Path("owners") / "providers" / safe_path_segment(self.provider) / bucket / safe_path_segment(self.owner_id)

    def to_dict(self, root: Path | None = None) -> dict[str, str]:
        owner_home = self.owner_home if root is None else root / self.owner_home
        return {
            "schema_version": "provider-identity.v1",
            "provider": safe_path_segment(self.provider),
            "provider_subject_id": safe_path_segment(self.provider_subject_id),
            "owner_kind": safe_path_segment(self.owner_kind),
            "owner_id": safe_path_segment(self.owner_id),
            "owner_home": str(owner_home),
            "canonical_user_id": safe_path_segment(self.canonical_user_id) if self.canonical_user_id else "",
            "display_name": self.display_name,
            "updated_at": _now_iso(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ProviderIdentityRecord:
        return cls(
            provider=str(payload.get("provider") or ""),
            provider_subject_id=str(payload.get("provider_subject_id") or ""),
            owner_kind=str(payload.get("owner_kind") or "user"),
            owner_id=str(payload.get("owner_id") or ""),
            canonical_user_id=str(payload.get("canonical_user_id") or ""),
            display_name=str(payload.get("display_name") or ""),
            owner_home_path=str(payload.get("owner_home") or ""),
        )

@dataclass(frozen=True)
class ProviderIdentityLookupReport:
    record: ProviderIdentityRecord | None
    load_errors: list[dict[str, object]]


# LLM: 调用方已核provider和主体来源；姓名不决定owner，既有关联及扩展字段保留；原锁忙明确报错不阻塞授权，空名/未变化零写入。
# 函数用途: 在原索引非阻塞锁内追加变化展示快照，坏索引不重建、不创建owner目录或执行网络/授权。
def remember_provider_display_names(
    home: MyAgentHomePaths, *, provider: str, names: dict[str, str], observed_at_ms: int | None = None,
) -> int:
    """按已认证来源的毫秒观察时间推进姓名水位；未提供时间时沿用原调用行为。"""
    if observed_at_ms is not None and (type(observed_at_ms) is not int or observed_at_ms < 0):
        raise ValueError(
            "PROVIDER_DISPLAY_OBSERVATION_INVALID。姓名未写入，observed_at_ms 应为非负整数毫秒。"
        )
    if not isinstance(provider, str) or not provider or safe_path_segment(provider) != provider or not isinstance(names, dict):
        raise ValueError('provider display identity is invalid')
    wanted = {}
    for subject, name in names.items():
        if not isinstance(subject, str) or not subject or safe_path_segment(subject) != subject:
            raise ValueError('provider display subject is invalid')
        if isinstance(name, str) and name.strip():
            wanted[subject] = ' '.join(name.split())[:80]
    if not wanted:
        return 0
    path = _provider_index_path(home, provider)
    with locked_json_path(path, blocking=False):
        snapshot = read_provider_identity_projection(home.root, provider)
        if snapshot.errors:
            error = snapshot.errors[0]
            raise ValueError(
                f"PROVIDER_IDENTITY_INDEX_INVALID ({error['code']}，第 {error['line_number']} 行)。"
                "姓名未写入，请检查原身份账本后重试。"
            )
        changed = _display_name_rows(home, provider, wanted, snapshot, observed_at_ms)
        if changed and snapshot.should_compact_observations():
            compact_provider_identity_observations(home.root, provider, snapshot, changed)
        elif changed:
            if snapshot.unterminated_blank_tail:
                # 通用追加器会隔离不完整对象。旧账尾的纯空白是合法分隔，应保留原字节。
                append_private_text_unlocked(path, "\n")
            append_private_jsonl_records_unlocked(path, changed)
        return len(changed)


def _bounded_feishu_display_name(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 256:
        return None
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in value):
        return None
    return " ".join(value.split())[:80] or None


def feishu_actor_display_name(actor: object) -> str | None:
    """仅从已认证的飞书发送者或点击者对象读取可选姓名字段。"""
    for key in ("display_name", "name"):
        value = actor.get(key) if isinstance(actor, Mapping) else getattr(actor, key, None)
        name = _bounded_feishu_display_name(value)
        if name is not None:
            return name
    return None


def remember_feishu_display_name(
    home: MyAgentHomePaths, *, open_id: str, display_name: object,
    observed_at_ms: int | None = None, raise_on_busy: bool = False,
) -> bool:
    """记录认证飞书姓名；需要保留重试责任的调用方可接收原锁繁忙异常。"""
    name = _bounded_feishu_display_name(display_name)
    if name is None or not isinstance(open_id, str) or not 3 < len(open_id) <= 128:
        return False
    if not open_id.startswith("ou_") or safe_path_segment(open_id) != open_id:
        return False
    try:
        return bool(remember_provider_display_names(
            home, provider="feishu", names={open_id: name}, observed_at_ms=observed_at_ms,
        ))
    except BlockingIOError:
        if raise_on_busy:
            raise
        return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


# 只更新展示字段和观察时间。没有原映射时仅创建 provider 默认个人展示记录。
def _display_name_rows(
    home: MyAgentHomePaths, provider: str, wanted: dict[str, str],
    snapshot: ProviderIdentityProjection, observed_at_ms: int | None,
) -> list[dict[str, object]]:
    changed = []
    for subject, name in wanted.items():
        original = snapshot.latest(subject)
        if original is not None:
            if original.get("provider") != provider:
                raise ValueError(
                    "PROVIDER_IDENTITY_BINDING_CONFLICT。姓名未写入，请核对主体的原身份绑定。"
                )
            if observed_at_ms is None:
                if original.get("display_name") == name:
                    continue
            elif not _newer_display_observation(original, observed_at_ms):
                continue
            updated = provider_identity_row_to_dict(original)
            updated.update(display_name=name, updated_at=_now_iso())
        else:
            updated = ProviderIdentityRecord(provider=provider, provider_subject_id=subject,
                owner_kind='user', owner_id=subject, display_name=name).to_dict(home.root)
        if observed_at_ms is not None:
            updated["display_name_observed_at_ms"] = observed_at_ms
        _validate_provider_identity_for_append(updated, provider)
        changed.append(updated)
    return changed


def _newer_display_observation(original: Mapping[str, object], observed_at_ms: int) -> bool:
    field = "display_name_observed_at_ms"
    if field not in original:
        return True
    previous = original[field]
    if type(previous) is not int or previous < 0:
        raise ValueError(
            "PROVIDER_DISPLAY_WATERMARK_INVALID。姓名未写入，请检查原身份账本的观察时间字段。"
        )
    return observed_at_ms > previous


def _validate_provider_identity_for_append(row: dict[str, object], provider: str) -> None:
    try:
        validate_provider_identity_row(row, provider)
        raw = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"PROVIDER_IDENTITY_RECORD_INVALID ({type(exc).__name__})。"
            "身份记录未写入，请检查字段类型、文本编码及扩展值后重试。"
        ) from exc
    if len(raw) > PROVIDER_IDENTITY_MAX_RECORD_BYTES:
        raise ValueError(
            "PROVIDER_IDENTITY_RECORD_TOO_LARGE。身份记录未写入，请缩减扩展字段后重试。"
        )


def lookup_provider_identity(
    home: MyAgentHomePaths, *, provider: str, provider_subject_id: str,
    snapshot: Mapping[str, ProviderIdentityRecord] | None = None,
) -> ProviderIdentityRecord | None:
    """查同一身份索引，管理列表可复用本次请求已核验的索引快照。"""
    if snapshot is not None:
        record = snapshot.get(provider_subject_id)
        return record if record and record.provider == provider else None
    return lookup_provider_identity_report(home, provider=provider, provider_subject_id=provider_subject_id).record


def lookup_provider_identity_report(
    home: MyAgentHomePaths,
    *,
    provider: str,
    provider_subject_id: str,
) -> ProviderIdentityLookupReport:
    context = "identity_store.provider_identity"
    path = str(_provider_index_path(home, provider))
    try:
        snapshot = read_provider_identity_projection(home.root, safe_path_segment(provider))
    except OSError as exc:
        error = runtime_error_report(exc, context=context)
        return ProviderIdentityLookupReport(None, [{**error, "path": path}])
    payload = snapshot.latest(provider_subject_id)
    load_errors = []
    for error in snapshot.errors:
        item = {**error, "context": context, "path": path}
        if error["line_number"]:
            item["line"] = error["line_number"]
        load_errors.append(item)
    record = ProviderIdentityRecord.from_dict(payload) if payload is not None else None
    return ProviderIdentityLookupReport(record, load_errors)


def _provider_index_path(home: MyAgentHomePaths, provider: str) -> Path:
    return home.provider_identity_dir / f"{safe_path_segment(provider)}.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "ProviderIdentityLookupReport",
    "ProviderIdentityRecord",
    "lookup_provider_identity",
    "lookup_provider_identity_report",
    "feishu_actor_display_name",
    "remember_feishu_display_name",
    "remember_provider_display_names",
]
