# LLM: 身份映射只由C/默认入口写；受限执行器仅复用既有canonical profile，原受控owner注记及展示追加不扩权。
# 模块用途: 管理provider与规范身份的原映射和注记，拒绝W新建身份而保留原私有写格式。
# LLM: 身份关联仍由原provider索引保存；认证来源的可选姓名只能改展示字段，不得改owner/canonical关联或授予权限。
# 模块用途: 管理规范身份链接和原展示索引，姓名更新沿同一文件锁保留原记录，不创建用户或平台连接。
from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..common.json_io import (
    append_private_jsonl_records,
    append_private_jsonl_records_unlocked,
    append_private_text_unlocked,
    jsonl_lines,
    locked_json_path,
    runtime_error_report,
    write_private_text_file_atomic,
)
from ..common.nofollow_fs import ensure_private_dir
from ..common.path_segments import safe_path_segment
from .home_layout import MyAgentHomePaths
from .local_user_channel_policy import require_local_user_channel
from .provider_identity_projection import (
    PROVIDER_IDENTITY_MAX_RECORD_BYTES,
    compact_provider_identity_observations,
    provider_identity_row_to_dict,
    read_provider_identity_projection,
    validate_provider_identity_row,
)

if TYPE_CHECKING:
    from .owner_resolver import OwnerHomeResult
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


@dataclass(frozen=True)
class ProviderOwnerResolutionReport:
    owner: OwnerHomeResult | None
    load_errors: list[dict[str, object]]


@dataclass(frozen=True)
class CanonicalIdentityLink:
    canonical_user_id: str
    provider: str
    provider_subject_id: str
    owner_id: str
    status: str = "active"
    path: Path | None = None

    def to_dict(self) -> dict[str, str]:
        return {
            "schema_version": "canonical-identity-link.v1",
            "canonical_user_id": safe_path_segment(self.canonical_user_id),
            "provider": safe_path_segment(self.provider),
            "provider_subject_id": safe_path_segment(self.provider_subject_id),
            "owner_id": str(self.owner_id or ""),
            "status": safe_path_segment(self.status),
            "updated_at": _now_iso(),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any], *, path: Path | None = None) -> CanonicalIdentityLink:
        return cls(
            canonical_user_id=str(payload.get("canonical_user_id") or ""),
            provider=str(payload.get("provider") or ""),
            provider_subject_id=str(payload.get("provider_subject_id") or ""),
            owner_id=str(payload.get("owner_id") or ""),
            status=str(payload.get("status") or "active"),
            path=path,
        )

@dataclass(frozen=True)
class CanonicalIdentityLinkRequest:
    canonical_user_id: str
    provider: str
    provider_subject_id: str
    owner_id: str
    status: str = "active"

@dataclass(frozen=True)
class CanonicalMemoryNote:
    canonical_user_id: str
    kind: str
    content: str
    source_owner_id: str
    path: Path

@dataclass(frozen=True)
class CanonicalMemoryNoteRequest:
    canonical_user_id: str
    kind: str
    content: str
    source_owner_id: str


# LLM: 身份链接账本走私有写（0600/0700）；owner 内与 home 级两处账本同口径。
# 函数用途: 把一条第三方身份链接写进两级账本。
# LLM: provider链接为全局事实；普通local/user纯Web门先于写入，原全局writer门不变。
# 函数用途: 阻止W改身份映射，保留原两级索引及JSONL格式。
def link_provider_identity(home: MyAgentHomePaths, record: ProviderIdentityRecord) -> Path:

    require_local_user_channel(record, "im")
    path = _provider_index_path(home, record.provider)
    # 私有追加：0600/0700，存量宽权限身份索引下次写入即收紧；内容逐字节不变。
    payload = record.to_dict(home.root)
    _validate_provider_identity_for_append(payload, payload["provider"])
    append_private_jsonl_records(path, [payload], sort_keys=True)
    return path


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


# LLM: 规范用户档案目录缺失按 0700 新建（pdp）；档案 JSON 走私有写（0600），已存在不覆盖。
# 函数用途: 确保某个规范用户 ID 的 profile.json 存在并返回路径。
# 函数用途: 对缺失规范身份先拒绝，已有身份供原受控注记复用而不修改全局资料。
def ensure_canonical_user_profile(home: MyAgentHomePaths, canonical_user_id: str, *, display_name: str = "") -> Path:
    canonical_id = safe_path_segment(canonical_user_id)
    profile = home.canonical_users_dir / canonical_id / "profile.json"
    ensure_private_dir(profile.parent)
    if not profile.exists():
        payload = {
            "schema_version": "canonical-user.v1",
            "canonical_user_id": canonical_id,
            "display_name": display_name,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        # 私有原子写：0600/0700，存量宽权限档案下次写入即收紧；序列化内容逐字节不变。
        write_private_text_file_atomic(profile, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return profile


# LLM: 规范身份链接走私有写（0600/0700）；JSONL 行格式不变。
# 函数用途: 把一条规范身份链接追加进身份账本。
# LLM: 规范身份链接仍是原全局账；拒门先于profile首建和两级追加，不把已有profile当写链接许可。
# 函数用途: 阻止W借已有规范档案新增身份绑定，普通模式的原回执和行格式不变。
def link_canonical_identity(home: MyAgentHomePaths, request: CanonicalIdentityLinkRequest) -> CanonicalIdentityLink:

    canonical_id = safe_path_segment(request.canonical_user_id)
    ensure_canonical_user_profile(home, canonical_id)
    link = CanonicalIdentityLink(
        canonical_user_id=canonical_id,
        provider=request.provider,
        provider_subject_id=request.provider_subject_id,
        owner_id=request.owner_id,
        status=request.status,
        path=_canonical_links_path(home, canonical_id),
    )
    # 私有追加：0600/0700，存量宽权限关联账下次写入即收紧；内容逐字节不变。
    append_private_jsonl_records(link.path, [link.to_dict()], sort_keys=True)
    append_private_jsonl_records(home.linked_identities_jsonl, [link.to_dict()], sort_keys=True)
    return link


def list_canonical_identity_links(home: MyAgentHomePaths, *, canonical_user_id: str) -> list[CanonicalIdentityLink]:
    path = _canonical_links_path(home, canonical_user_id)
    if not path.exists():
        return []
    links: list[CanonicalIdentityLink] = []
    # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
    for row in jsonl_lines(path.read_text(encoding="utf-8")):
        payload = _json_object(row)
        if not payload:
            continue
        links.append(CanonicalIdentityLink.from_dict(payload, path=path))
    return links


def canonical_memory_note_path(home: MyAgentHomePaths, canonical_user_id: str) -> Path:
    return home.canonical_users_dir / safe_path_segment(canonical_user_id) / "memory" / "long_term" / "notes.jsonl"


# LLM: 记忆注记走私有写（0600/0700）；JSONL 行格式不变。
# 函数用途: 为规范用户写一条记忆注记。
def write_canonical_memory_note(home: MyAgentHomePaths, request: CanonicalMemoryNoteRequest) -> CanonicalMemoryNote:
    canonical_id = safe_path_segment(request.canonical_user_id)
    ensure_canonical_user_profile(home, canonical_id)
    path = canonical_memory_note_path(home, canonical_id)
    payload = {
        "schema_version": "canonical-memory-note.v1",
        "canonical_user_id": canonical_id,
        "kind": safe_path_segment(request.kind),
        "content": str(request.content or ""),
        "source_owner_id": str(request.source_owner_id or ""),
        "created_at": _now_iso(),
    }
    # 私有追加：0600/0700，存量宽权限 canonical 记忆账下次写入即收紧；内容逐字节不变。
    append_private_jsonl_records(path, [payload], sort_keys=True)
    return CanonicalMemoryNote(
        canonical_user_id=canonical_id,
        kind=str(payload["kind"]),
        content=str(payload["content"]),
        source_owner_id=str(payload["source_owner_id"]),
        path=path,
    )


def resolve_owner_from_provider_identity(
    home: MyAgentHomePaths,
    *,
    provider: str,
    provider_subject_id: str,
):
    return resolve_owner_from_provider_identity_report(home, provider=provider, provider_subject_id=provider_subject_id).owner


# LLM: 旧绑定解析也先核纯Web门再物化home；缺记录与坏索引仍沿原报告，不扩大管理员权限。
# 函数用途: 将可用IM身份映射到规范owner，禁止普通本地账号借旧绑定入站。
def resolve_owner_from_provider_identity_report(
    home: MyAgentHomePaths,
    *,
    provider: str,
    provider_subject_id: str,
) -> ProviderOwnerResolutionReport:
    lookup = lookup_provider_identity_report(home, provider=provider, provider_subject_id=provider_subject_id)
    if lookup.record is None:
        return ProviderOwnerResolutionReport(None, lookup.load_errors)
    from .owner_resolver import OwnerIdentity, ensure_owner_home

    record = lookup.record
    require_local_user_channel(record, provider)
    if record.provider == "local" and record.owner_kind == "main":
        identity = OwnerIdentity.local_main()
    elif record.owner_kind == "group":
        identity = OwnerIdentity.provider_group(record.provider, record.owner_id)
    else:
        identity = OwnerIdentity.provider_user(record.provider, record.owner_id)
    return ProviderOwnerResolutionReport(ensure_owner_home(home.root, identity), lookup.load_errors)


def _provider_index_path(home: MyAgentHomePaths, provider: str) -> Path:
    return home.provider_identity_dir / f"{safe_path_segment(provider)}.jsonl"


def _canonical_links_path(home: MyAgentHomePaths, canonical_user_id: str) -> Path:
    return home.canonical_users_dir / safe_path_segment(canonical_user_id) / "linked_identities.jsonl"


def _json_object(row: str) -> dict[str, Any]:
    try:
        payload = json.loads(row)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "CanonicalIdentityLink",
    "CanonicalIdentityLinkRequest",
    "CanonicalMemoryNote",
    "CanonicalMemoryNoteRequest",
    "ProviderIdentityLookupReport",
    "ProviderOwnerResolutionReport",
    "ProviderIdentityRecord",
    "canonical_memory_note_path",
    "ensure_canonical_user_profile",
    "link_provider_identity",
    "link_canonical_identity",
    "list_canonical_identity_links",
    "lookup_provider_identity",
    "lookup_provider_identity_report",
    "feishu_actor_display_name",
    "remember_feishu_display_name",
    "remember_provider_display_names",
    "resolve_owner_from_provider_identity",
    "resolve_owner_from_provider_identity_report",
    "write_canonical_memory_note",
]
