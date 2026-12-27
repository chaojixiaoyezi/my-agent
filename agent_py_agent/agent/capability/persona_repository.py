# 模块用途: 安全加载并按用户隔离地修改 SOUL/USER/AGENTS，同时保存首次修改前基线和后续版本。
"""Owner-scoped Persona repository with guarded loading and versioned writes."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..common.bounded_read import read_at_most
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.json_io import (
    locked_json_path,
)
from ..common.step_looks import step_real_path
from ..path_access_policy import resolve_access_path
from ..user_space.owner_quota import (
    OwnerQuotaAdmission,
    OwnerQuotaChange,
    OwnerQuotaEnforcer,
    owner_quota_enforcer_from_policy,
)
from ..user_space.persona_templates import (
    FACTORY_AGENTS_SEED_VERSION,
    factory_agents_seed_for_sha256,
)
from .agents_source_contract import AgentsContractError, AgentsSourceSnapshot
from .agents_source_files import loaded_default_identity
from .agents_source_limits import enforce_agents_write_limit
from .agents_source_read_lock import source_read_boundary
from .persona_snapshot_transaction import (
    rollback_snapshots,
    snapshot_transaction,
    verify_snapshots,
    write_version_snapshot,
)
from .persona_storage_io import (
    PersonaRecovery,
    planned_recovery_names,
    versions_lock,
)
from .persona_storage_io import append_version_records as append_private_jsonl_records
from .persona_version_ledger import (
    PersonaLedgerPublishedError,
    _ledger_image,
    append_persona_versions,
    read_version_records,
    retained_ledger_bytes,
)

# 人设文档内存缓存最大条目数上限。
_PERSONA_DOC_CACHE_MAX_ENTRIES = 1024
_PERSONA_DOC_CACHE: OrderedDict[tuple[object, ...], PersonaDocumentSnapshot] = OrderedDict()
_PERSONA_DOC_CACHE_LOCK = threading.Lock()
_LAZY_IMPORT_LOCK = threading.Lock()
_SCAN_MEMORY_CONTENT: Any = None
_MANAGED_GOVERNANCE_FNS: tuple[Any, Any] | None = None
_STDLIB_PATH_READ_BYTES = Path.read_bytes


def _get_scan_memory_content():
    fn = _SCAN_MEMORY_CONTENT
    if fn is None:
        with _LAZY_IMPORT_LOCK:
            fn = _SCAN_MEMORY_CONTENT
            if fn is None:
                from ..memory_store.security import scan_memory_content

                fn = scan_memory_content
                globals()["_SCAN_MEMORY_CONTENT"] = fn
    return fn


def _get_managed_governance() -> tuple[Any, Any]:
    fns = _MANAGED_GOVERNANCE_FNS
    if fns is None:
        with _LAZY_IMPORT_LOCK:
            fns = _MANAGED_GOVERNANCE_FNS
            if fns is None:
                from ..user_space.managed_user_governance import (
                    _persona_governance,
                    prepend_managed_persona_base,
                )

                fns = (_persona_governance, prepend_managed_persona_base)
                globals()["_MANAGED_GOVERNANCE_FNS"] = fns
    return fns


def _invalidate_persona_doc_cache(path: Path) -> None:
    resolved_key = str(path.resolve(strict=False))
    with _PERSONA_DOC_CACHE_LOCK:
        stale_keys = [key for key in _PERSONA_DOC_CACHE if key[0] == resolved_key]
        for key in stale_keys:
            _PERSONA_DOC_CACHE.pop(key, None)

_TARGET_ATTR = {
    "soul": "owner_soul_md",
    "user": "owner_user_md",
    "agents": "owner_agents_md",
}
# 人设文件最大字节数，防止损坏文件拖垮加载。
_MAX_PERSONA_FILE_BYTES = 2 * 1024 * 1024
# 人设提示词默认最大字符数，超长截断。
_DEFAULT_PROMPT_MAX_CHARS = 20_000
# USER.md 新增同键不同值条目时，回执最多列出的同键旧条目数。
_SAME_KEY_ENTRIES_MAX_ENTRIES = 8
# 同键旧条目在回执里的单行预览最多字符数。
_SAME_KEY_PREVIEW_MAX_CHARS = 120
_LEGACY_TEMPLATE_PLACEHOLDER_VALUES = frozenset({
    "(简短结论 / 详细解释 / 带步骤)",
    "(格式、长度、要不要代码/表格/要点)",
    "(预算 / 合规 / 设备 / 不能碰的)",
})


class PersonaRepositoryError(RuntimeError):
    """Base error for guarded Persona operations."""


class PersonaConflictError(PersonaRepositoryError):
    """The caller's file snapshot is stale."""


class PersonaOperationSupersededError(PersonaConflictError):
    """A different operation committed first from the fenced snapshot."""


class PersonaEntryNotFoundError(PersonaRepositoryError):
    """A stable Persona entry id no longer exists."""


class PersonaSecurityError(PersonaRepositoryError):
    """A Persona file failed a boundary or injection guard."""


@dataclass(frozen=True)
class PersonaLoadDiagnostic:
    target: str
    state: str
    sha256: str = ""
    bytes: int = 0
    chars: int = 0
    truncated: bool = False
    blocked_lines: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# LLM: 正文和诊断来自同一加载结果，来源metadata只描述冻结版本不授予权限；同步检查prompt冻结与撤权。
# 类用途: 保存一次人格加载的正文、诊断及AGENTS来源信息。
@dataclass(frozen=True)
class PersonaDocumentSnapshot:
    target: str
    content: str
    diagnostic: PersonaLoadDiagnostic
    agents_source: AgentsSourceSnapshot | None = None
    agents_source_metadata: dict | None = None


@dataclass(frozen=True)
class PersonaMutationRequest:
    """Typed mutation options keep the repository API and lock path compact."""

    target: str
    action: str
    content: str = ""
    entry_id: str = ""
    source_quote: str = ""
    confirmed: bool = False
    expected_sha256: str = ""
    rollback_version: int | None = None
    source: str = "agent_tool"

    def __post_init__(self) -> None:
        object.__setattr__(self, "target", str(self.target or "").strip().lower())
        object.__setattr__(self, "action", str(self.action or "add").strip().lower())
        if self.rollback_version is not None:
            object.__setattr__(self, "rollback_version", int(self.rollback_version))


@dataclass(frozen=True)
class PersonaMutationFence:
    operation_id: str
    expected_revision: int


@dataclass(frozen=True)
class PersonaBatchMutationRequest:
    """Atomic ordered Persona mutations against one owner-scoped target."""

    target: str
    operations: tuple[PersonaMutationRequest, ...]
    expected_sha256: str = ""
    source: str = "agent_tool"
    # LLM: 迁移工具在删除前核对「版本账本尾」（文件长度+最后一条记录摘要）——计划之后任何写入，
    #   即使正文 sha 恰好恢复原值（删除后重添同文），也会让前提失效；空串表示普通调用方不核对。
    expected_versions_tail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "target", str(self.target or "").strip().lower())
        object.__setattr__(self, "operations", tuple(self.operations))


@dataclass(frozen=True)
class _PreparedPersonaBaseline:
    """Immutable version zero captured immediately before the first real mutation."""

    content: str
    sha256: str
    backup_path: Path
    record: dict[str, object]


@dataclass(frozen=True)
class _PreparedPersonaMutation:
    """Complete multi-file mutation projected before any authority write."""

    previous: str
    previous_sha: str
    next_text: str
    next_sha: str
    prior_content: str
    next_entry_id: str
    version: int
    backup_path: Path
    record: dict[str, object]
    operation_results: tuple[dict[str, object], ...] = ()
    baseline: _PreparedPersonaBaseline | None = None


# LLM: 来源身份及原SHA不变；显式预算裁剪提示视图，默认保留合法全量规则并记录软预算诊断。
# 函数用途: 将AGENTS来源转成安全提示投影，保留原件、来源授权与版本身份。
def _load_agents_source_document(repository):
    try:
        result = repository.agents_source.load()
        snapshot = result.snapshot
        if result.content is None:
            return PersonaDocumentSnapshot("agents", "", PersonaLoadDiagnostic("agents", "security", detail=snapshot.failure_code),
                                           agents_source=snapshot)
        identity = loaded_default_identity(repository.owner_home / "AGENTS.md", snapshot)
        metadata = ({"snapshot": snapshot.to_dict(), "identity": identity, "checked_urls": []}
                    if identity else repository.agents_source.activation_metadata(snapshot))
    except AgentsContractError as error:
        return PersonaDocumentSnapshot("agents", "", PersonaLoadDiagnostic("agents", "security", detail=error.code))
    raw = result.content
    display = raw.replace("\r\n", "\n").replace("\r", "\n") if snapshot.kind == "owner_default" else raw
    prompt_content = display
    if snapshot.kind == "owner_default" and snapshot.config_version == 1 and snapshot.revision == 0 and snapshot.status == "ready":
        prompt_content = _factory_agents_prompt(repository, display, snapshot.content_sha256)
    sanitized, blocked = _sanitize_persona_text(prompt_content)
    explicit_max = getattr(repository, "_explicit_prompt_max_chars", repository.prompt_max_chars)
    content, truncated = (sanitized, False) if explicit_max is None else _bounded_prompt_content(sanitized, explicit_max)
    state = "blocked" if blocked else ("truncated" if truncated else "ok")
    details = [f"factory_seed:v{FACTORY_AGENTS_SEED_VERSION}; original_preserved"] if prompt_content != display else []
    if explicit_max is None and len(sanitized) > _DEFAULT_PROMPT_MAX_CHARS:
        details.append(f"over_soft_budget:{_DEFAULT_PROMPT_MAX_CHARS}")
    diagnostic = PersonaLoadDiagnostic("agents", state, _sha256_text(display), len(raw.encode()), len(display), truncated, blocked, "; ".join(details))
    return PersonaDocumentSnapshot("agents", content, diagnostic, snapshot, metadata)


# LLM: 列举/摘要/版本及旧变更路径共用；显式来源不能退回默认文件，URL不能经本地写入绕过只读。
# 函数用途: 防止旧Persona API修改没有被本次来源授权指向的默认原件。
def _require_legacy_persona_target(repository, target: str) -> None:
    if target != "agents" or repository.agents_source is None:
        return
    if repository.agents_source.configuration().kind != "owner_default":
        raise PersonaRepositoryError("AGENTS_SOURCE_NATIVE_API_REQUIRED")


class PersonaRepository:
    """Single owner-local authority for SOUL/USER/AGENTS loading and mutation."""

    def __init__(
        self,
        *,
        owner_home: str | Path,
        soul_path: str | Path,
        user_path: str | Path,
        agents_path: str | Path,
        prompt_max_chars: int | None = None,
        quota_enforcer: OwnerQuotaEnforcer | None = None,
    ) -> None:
        self.owner_home = step_real_path(owner_home)
        self.paths = {
            "soul": Path(soul_path).absolute(),
            "user": Path(user_path).absolute(),
            "agents": Path(agents_path).absolute(),
        }
        self._explicit_prompt_max_chars = None if prompt_max_chars is None else max(256, int(prompt_max_chars))
        self.prompt_max_chars = _DEFAULT_PROMPT_MAX_CHARS if self._explicit_prompt_max_chars is None else self._explicit_prompt_max_chars
        self.versions_path = self.owner_home / "persona" / "versions.jsonl"
        self.backups_dir = self.owner_home / "persona" / "backups"
        self.quota_enforcer = quota_enforcer or owner_quota_enforcer_from_policy(self.owner_home)
        self.agents_source = None

    @classmethod
    def from_home_paths(
        cls,
        home_paths: object,
        *,
        prompt_max_chars: int | None = None,
        quota_enforcer: OwnerQuotaEnforcer | None = None,
    ):
        soul_path = getattr(home_paths, "owner_soul_md", "")
        user_path = getattr(home_paths, "owner_user_md", "")
        agents_path = getattr(home_paths, "owner_agents_md", "")
        owner_home = getattr(home_paths, "owner_home_dir", "")
        if not owner_home:
            candidates = [
                Path(value).parent for value in (soul_path, user_path, agents_path) if value
            ]
            owner_home = candidates[0] if candidates else ""
        if not owner_home:
            raise PersonaRepositoryError("owner home is unavailable")
        return cls(
            owner_home=owner_home,
            soul_path=soul_path,
            user_path=user_path,
            agents_path=agents_path,
            prompt_max_chars=prompt_max_chars,
            quota_enforcer=quota_enforcer,
        )

    @classmethod
    def from_owner_result(
        cls,
        owner: object,
        *,
        prompt_max_chars: int | None = None,
        quota_enforcer: OwnerQuotaEnforcer | None = None,
    ):
        return cls(
            owner_home=getattr(owner, "home_dir", ""),
            soul_path=getattr(owner, "soul_md", ""),
            user_path=getattr(owner, "user_md", ""),
            agents_path=getattr(owner, "agents_md", ""),
            prompt_max_chars=prompt_max_chars,
            quota_enforcer=quota_enforcer
            or owner_quota_enforcer_from_policy(
                getattr(owner, "home_dir", ""),
                quota_path=getattr(owner, "quota_json", None),
            ),
        )

    # LLM: admin_locked只认宿主治理及owner canonical AGENTS；其余保显式来源原生API和owner边界。
    # 函数用途: 解析人格路径，管理员锁定不能被旧agents_path或自定义来源覆盖。
    def path_for(self, target: str) -> Path:
        return self._document_paths(target)[0]

    # 函数用途: 一次校验同时给出原路径和缓存标识使用的真实路径，读取仍沿原路径执行防链接检查。
    def _document_paths(self, target: str) -> tuple[Path, Path]:
        _require_legacy_persona_target(self, target)
        if target not in self.paths:
            raise ValueError(f"unknown persona target: {target}")
        path = self.paths[target]
        if target == "agents":
            _persona_governance, _ = _get_managed_governance()
            context = _persona_governance(self.owner_home)
            if context is not None and context[0].policy()["persona_mode"] == "admin_locked":
                path = self.owner_home / "AGENTS.md"
        if not str(path):
            raise PersonaRepositoryError(f"{target} path is unavailable")
        resolved = resolve_access_path(path)
        try:
            resolved.relative_to(self.owner_home)
        except ValueError as exc:
            raise PersonaSecurityError(f"{target} path escapes owner home") from exc
        return path, resolved

    def snapshot(self) -> dict[str, PersonaDocumentSnapshot]:
        return {target: self.load(target) for target in ("agents", "soul", "user")}

    # 函数用途: 给同一步的线程渲染核对原件。显式来源、管理员底稿或刚写过的文档仍逐次加载。
    def projection_stamp(self) -> tuple | None:
        from .agents_source_repository import AgentsSourceRepository

        source = self.agents_source
        if (not isinstance(source, AgentsSourceRepository) or source.owner_home != self.owner_home
                or source.default_path != self.paths["agents"] or source.config_path != self.versions_path.parent / "agents_source.json"):
            return None
        governance, _ = _get_managed_governance()
        if governance(self.owner_home) is not None:
            return None
        try:
            if resolve_access_path(self.owner_home) != self.owner_home:
                return None
            stamps = []
            for path in self.paths.values():
                if path.parent != self.owner_home:
                    return None
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns))):
                    return None
                stamps.append((str(path), cache_stat_signature(info)))
        except (OSError, ValueError, RuntimeError):  # absent: 无法核实原件时交还原加载流程给出准确诊断。
            return None
        factory = _agents_factory_cache_stamp(self)
        if factory is None or not (factory == ("no_persona_dir",)
                                   or (factory[0] == "default_path" and factory[2] == ("missing",))):
            return None
        return source, self._explicit_prompt_max_chars, factory, tuple(stamps)

    # LLM: 只汇总既有安全加载诊断，不暴露正文或私有路径。
    # 函数用途: 返回运行时人格来源健康状态。
    def runtime_snapshot(self) -> dict[str, object]:
        return _persona_runtime_snapshot(self)

    # LLM: 安全加载和原IO拒绝不变；受管用户再从宿主权威前置管理员底线，不读取可篡改镜像。
    # 函数用途: 加载当前人格并合并受管用户的管理员基础约束。
    def load(self, target: str) -> PersonaDocumentSnapshot:
        _, prepend_managed_persona_base = _get_managed_governance()

        if target == "agents" and self.agents_source is not None:
            return prepend_managed_persona_base(self, target, _load_agents_source_document(self))
        try:
            path, resolved = self._document_paths(target)
            try:
                info = path.lstat()
            except FileNotFoundError:
                return prepend_managed_persona_base(self, target, _empty_persona_snapshot(target, "missing"))
            resolved_key = str(resolved)
            max_chars_key = getattr(self, "_explicit_prompt_max_chars", self.prompt_max_chars)
            factory_stamp: tuple[object, ...] | None = _agents_factory_cache_stamp(self) if target == "agents" else ()
            cached: PersonaDocumentSnapshot | None = None
            if (
                factory_stamp is not None
                and stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns))
            ):
                cache_key = (
                    resolved_key,
                    target,
                    *cache_stat_signature(info),
                    max_chars_key,
                    factory_stamp,
                )
                # 锁内只做纯内存缓存命中与LRU维护，严禁在持锁期间做任何治理或文件I/O。
                with _PERSONA_DOC_CACHE_LOCK:
                    cached = _PERSONA_DOC_CACHE.get(cache_key)
                    if cached is not None:
                        _PERSONA_DOC_CACHE.move_to_end(cache_key)
            if cached is not None:
                return prepend_managed_persona_base(self, target, cached)
            with locked_json_path(path):
                factory_stamp_before = _agents_factory_cache_stamp(self) if target == "agents" else ()
                snapshot, read_stat = _load_persona_unlocked_with_stat(self, target)
                if snapshot.diagnostic.state not in {"io", "security"} and read_stat is not None:
                    try:
                        post_info = path.lstat()
                    except OSError:
                        post_info = None
                    post_factory_stamp = _agents_factory_cache_stamp(self) if target == "agents" else ()
                    # 仅当真正读取的FD代次指纹与读后路径lstat、工厂账本印记完全一致且离开2秒窗口时才入缓存。
                    if (
                        post_info is not None
                        and stat.S_ISREG(post_info.st_mode)
                        and post_info.st_nlink == 1
                        and cache_stat_signature(read_stat) == cache_stat_signature(post_info)
                        and cache_entry_trustworthy(max(post_info.st_mtime_ns, post_info.st_ctime_ns))
                        and factory_stamp_before is not None
                        and post_factory_stamp == factory_stamp_before
                    ):
                        post_key = (
                            resolved_key,
                            target,
                            *cache_stat_signature(post_info),
                            max_chars_key,
                            post_factory_stamp,
                        )
                        with _PERSONA_DOC_CACHE_LOCK:
                            _PERSONA_DOC_CACHE[post_key] = snapshot
                            _PERSONA_DOC_CACHE.move_to_end(post_key)
                            while len(_PERSONA_DOC_CACHE) > _PERSONA_DOC_CACHE_MAX_ENTRIES:
                                _PERSONA_DOC_CACHE.popitem(last=False)
            return prepend_managed_persona_base(self, target, snapshot)
        except (PersonaSecurityError, OSError) as exc:
            state = "security" if isinstance(exc, PersonaSecurityError) else "io"
            return PersonaDocumentSnapshot(target, "", PersonaLoadDiagnostic(target=target, state=state, detail=str(exc)))

    def list_entries(self, target: str) -> dict[str, object]:
        with locked_json_path(self.path_for(target)):
            return self._list_entries_locked(target)

    # LLM: 迁移等调用者已持目标锁；再持来源读边界，防原生来源写者绕过目标锁修改正文。
    # 函数用途: 为条目、诊断和摘要取得同一完整版本，不重入目标flock。
    def _list_entries_locked(self, target: str) -> dict[str, object]:
        with _persona_source_read_boundary(self, target):
            return self._list_entries_source_locked(target)

    # LLM: 目标和可选来源读边界均已持有；历史读取仍按target→source→versions锁序。
    # 函数用途: 将同一版本正文和账本信息投影为可展示条目。
    def _list_entries_source_locked(self, target: str) -> dict[str, object]:
        path = self.path_for(target)
        snapshot = _load_persona_unlocked(self, target)
        if snapshot.diagnostic.state in {"security", "io"}:
            raise PersonaRepositoryError(snapshot.diagnostic.detail or snapshot.diagnostic.state)
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
        result = {
            "target": target,
            # Listing is model-visible. Unsafe source lines retain a stable id
            # so they can be removed, but their untrusted text is never echoed.
            "entries": _persona_entries_for_output(raw, target),
            "sha256": _sha256_text(raw),
            "version": self._current_version(target, _sha256_text(raw)),
            "diagnostic": snapshot.diagnostic.to_dict(),
        }
        if target == "soul":
            # 已持有正文锁，不再调用 load。管理员底稿只进入展示正文，不参与条目编辑或文件 CAS。
            from ..plugin_host.errors import HostAPIError

            _, prepend_managed_persona_base = _get_managed_governance()
            try:
                effective = prepend_managed_persona_base(self, target, snapshot)
            except (HostAPIError, UnicodeDecodeError) as exc:
                raise PersonaRepositoryError(f"无法核实管理员人设底稿（{getattr(exc, 'code', 'UTF-8')}）") from exc
            visible, blocked = _sanitize_persona_text(_without_persona_comments(effective.content))
            result["content"], truncated = _bounded_prompt_content(visible, self.prompt_max_chars)
            result["content_incomplete"] = bool(
                truncated or blocked or snapshot.diagnostic.truncated or snapshot.diagnostic.blocked_lines
            )
        return result

    def history(self, target: str) -> list[dict[str, object]]:
        self.path_for(target)
        with versions_lock(self.versions_path):
            records = read_version_records(self.versions_path)
        return [row for row in records if str(row.get("target") or "") == target]

    def current_sha256(self, target: str) -> str:
        path = self.path_for(target)
        with locked_json_path(path), _persona_source_read_boundary(self, target):
            return self._current_sha256_locked(target)

    def mutation_revision(self, target: str) -> tuple[str, int]:
        path = self.path_for(target)
        with locked_json_path(path), _persona_source_read_boundary(self, target):
            if path.is_symlink() or path.exists() and not path.is_file():
                raise PersonaSecurityError("persona target must be a regular file")
            return self._current_sha256_locked(target), _latest_persona_revision(self.history(target))

    def _current_sha256_locked(self, target: str) -> str:
        path = self.path_for(target)
        if target == 'agents' and self.agents_source is not None:
            return _agents_source_sha256(self)
        return _sha256_text(path.read_text(encoding="utf-8") if path.exists() else "")

    # LLM: 群租约与受管用户锁同时复核；admin_override只在宿主治理活栈生效，不由布尔参数授管理员权。
    # 函数用途: 先核人格治理和原群权限，再执行配额及版本事务。
    def mutate(self, request: PersonaMutationRequest, *, admin_override: bool = False,
               fence: PersonaMutationFence | None = None) -> dict[str, object]:
        from ..user_space.group_authorization_context import require_group_persona_lease
        from ..user_space.managed_user_governance import require_managed_persona_write

        require_managed_persona_write(self.owner_home, request.target, asdict(request), admin_override=admin_override)
        require_group_persona_lease(self.path_for(request.target))
        with self.quota_enforcer.admission() as admission:
            return _mutate_persona_document(self, admission, request, fence=fence)

    # LLM: 批量与单项共守受管锁及原群门；锁内CAS一次提交，不以批量API绕过人格治理。
    # 函数用途: 核对原群权限后原子提交一组人格变更。
    def mutate_batch(self, request: PersonaBatchMutationRequest) -> dict[str, object]:
        from ..user_space.group_authorization_context import require_group_persona_lease
        from ..user_space.managed_user_governance import require_managed_persona_write

        require_managed_persona_write(self.owner_home, request.target, {"operation": "mutate_batch", **asdict(request)})
        require_group_persona_lease(self.path_for(request.target))
        with self.quota_enforcer.admission() as admission:
            return _mutate_persona_batch_document(self, admission, request)

    # LLM: 做梦整合适配 70+ 条超批量场景，必须严格限制在 target='user'；通过同一目标锁、配额、扫描、CAS 与账本原子提交。
    # 函数用途: 原子提交 USER.md 周期性做梦整合正文，记录整合前版本与备份引用，严禁触及 AGENTS.md/SOUL.md。
    def consolidate_user_profile(
        self,
        *,
        target: str = "user",
        consolidated_content: str,
        expected_sha256: str = "",
        expected_versions_tail: str = "",
        source: str = "user_profile_dream",
        pre_dream_backup_ref: str = "",
        dream_run_id: str = "",
        source_quote: str = "",
    ) -> dict[str, object]:
        normalized_target = str(target or "").strip().lower()
        if normalized_target != "user":
            raise PersonaSecurityError(
                f"PERSONA_DREAM_TARGET_FORBIDDEN: Periodic dreaming only supports target='user' (USER.md); {normalized_target!r} is forbidden."
            )
        from ..memory_store.jsonl import _managed_learning_policy_block, _managed_policy_scope
        from ..plugin_host.errors import HostAPIError
        from ..user_space.group_authorization_context import require_group_persona_lease
        from ..user_space.managed_user_governance import require_managed_persona_write

        require_managed_persona_write(
            self.owner_home,
            "user",
            {
                "operation": "consolidate_user_profile",
                "source": source,
                "dream_run_id": dream_run_id,
            },
        )
        require_group_persona_lease(self.path_for("user"))
        with self.quota_enforcer.admission() as admission:
            with _managed_policy_scope(self.owner_home) as governance:
                block_code = _managed_learning_policy_block(governance, "user")
                if block_code:
                    raise HostAPIError(block_code, 403, outcome="not_started")
                return _consolidate_user_profile_document(
                    self,
                    admission,
                    consolidated_content=consolidated_content,
                    expected_sha256=expected_sha256,
                    expected_versions_tail=expected_versions_tail,
                    source=source,
                    pre_dream_backup_ref=pre_dream_backup_ref,
                    dream_run_id=dream_run_id,
                    source_quote=source_quote,
                )

    def _write_version_snapshot(
        self,
        target: str,
        version: int,
        sha256: str,
        content: str,
    ) -> Path:
        return write_version_snapshot(self._version_snapshot_path(target, version, sha256), content)

    def _version_snapshot_path(self, target: str, version: int, sha256: str) -> Path:
        return self.backups_dir / target / f"{version:08d}-{sha256}.md"

    def _content_for_version(self, target: str, version: int) -> str:
        rows = [row for row in self.history(target) if int(row.get("version") or 0) == version]
        if not rows:
            raise PersonaEntryNotFoundError(f"persona version {version} not found")
        ref = str(rows[-1].get("backup_ref") or "")
        path = (self.owner_home / ref).resolve(strict=False)
        try:
            path.relative_to(self.backups_dir.resolve(strict=False))
        except ValueError as exc:
            raise PersonaSecurityError("persona backup path escapes owner backup root") from exc
        content = path.read_text(encoding="utf-8")
        if _sha256_text(content) != str(rows[-1].get("sha256") or ""):
            raise PersonaSecurityError("persona backup hash mismatch")
        return content

    def _next_version(self, target: str) -> int:
        versions = [int(row.get("version") or 0) for row in self.history(target)]
        return max(versions, default=0) + 1

    def _current_version(self, target: str, current_sha: str) -> int:
        rows = [row for row in self.history(target) if str(row.get("sha256") or "") == current_sha]
        return max((int(row.get("version") or 0) for row in rows), default=0)


def _mutate_persona_document(
    repository: PersonaRepository,
    admission: OwnerQuotaAdmission,
    request: PersonaMutationRequest,
    *,
    fence: PersonaMutationFence | None = None,
) -> dict[str, object]:
    if request.action not in {"add", "replace", "remove", "rollback"}:
        raise ValueError(f"unsupported persona action: {request.action}")
    path = repository.path_for(request.target)
    with locked_json_path(path):
        if path.exists() and (path.is_symlink() or not path.is_file()):
            raise PersonaSecurityError("persona target must be a regular file")
        operation = None
        if fence is not None:
            operation = _fenced_persona_operation(request, fence)
            records = repository.history(request.target)
            receipt = _replay_persona_operation(records, operation)
            if receipt is not None:
                return receipt
            if _latest_persona_revision(records) != fence.expected_revision:
                # 后一版明确接续冻结正文时，才能证明是另一操作先用了这一修订号。
                if any(row.get('version') == fence.expected_revision + 1
                       and row.get('previous_sha256') == request.expected_sha256 for row in records):
                    raise PersonaOperationSupersededError('another operation committed from the frozen persona revision')
                raise PersonaConflictError("persona revision changed since the operation was claimed")
        document_existed = path.exists()
        previous = path.read_text(encoding="utf-8") if document_existed else ""
        prepared = _prepare_persona_mutation(repository, request, previous)
        if isinstance(prepared, dict):
            return prepared
        if operation is not None:
            prepared.record['operation'] = operation
        _commit_persona_mutation(repository, prepared, _PersonaCommitContext(path, document_existed, admission))
    return _persona_mutation_result(request, prepared)


def _latest_persona_revision(records) -> int:
    return max((int(row.get('version') or 0) for row in records), default=0)


def _fenced_persona_operation(request, fence) -> dict[str, object]:
    if (not fence.operation_id or not request.expected_sha256
            or type(fence.expected_revision) is not int or fence.expected_revision < 0):
        raise ValueError('persona operation requires an identity and a frozen revision')
    encoded = json.dumps(asdict(request), ensure_ascii=False, sort_keys=True).encode('utf-8')
    return {'id': fence.operation_id, 'expected_revision': fence.expected_revision,
            'fingerprint': hashlib.sha256(encoded).hexdigest()}


def _replay_persona_operation(records, operation):
    # 版本账本的提交证明先于 CAS 核对，随后的人格修改不会使原操作重做。
    for row in reversed(records):
        saved = row.get('operation')
        if not isinstance(saved, dict) or saved.get('id') != operation['id']:
            continue
        if saved != operation:
            raise PersonaConflictError('persona operation identity conflicts with its committed request')
        return {**{key: row[key] for key in ('target', 'action', 'version', 'sha256', 'entry_id', 'backup_ref')},
                'ok': True, 'changed': False, 'replayed': True}
    return None


def _mutate_persona_batch_document(
    repository: PersonaRepository,
    admission: OwnerQuotaAdmission,
    request: PersonaBatchMutationRequest,
) -> dict[str, object]:
    if len(request.operations) > 32:
        raise ValueError("persona batch exceeds 32 operations")
    with locked_json_path(repository.path_for(request.target)):
        return _mutate_persona_batch_locked(repository, admission, request)


# LLM: 调用方必须已持 quota admission 和本目标的人格锁；仍执行完整 CAS、版本尾、内容与配额校验。
# 普通入口的 32 操作限制留在锁外入口；可信迁移可在同一持锁区内一次提交全部已重判定删除。
# 函数用途: 不重复取锁地准备并提交一个原子批次，返回锁内采样的账本尾。
def _mutate_persona_batch_locked(
    repository: PersonaRepository,
    admission: OwnerQuotaAdmission,
    request: PersonaBatchMutationRequest,
) -> dict[str, object]:
    if request.target not in _TARGET_ATTR:
        raise ValueError(f"unknown persona target: {request.target}")
    if not request.operations:
        raise ValueError("persona batch operations are required")
    for operation in request.operations:
        if operation.target != request.target:
            raise ValueError("all persona batch operations must use the batch target")
        if operation.action not in {"add", "replace", "remove"}:
            raise ValueError("persona batch supports add/replace/remove only")
    path = repository.path_for(request.target)
    if path.exists() and (path.is_symlink() or not path.is_file()):
        raise PersonaSecurityError("persona target must be a regular file")
    document_existed = path.exists()
    previous = path.read_text(encoding="utf-8") if document_existed else ""
    prepared = _prepare_persona_batch_mutation(repository, request, previous)
    if isinstance(prepared, dict):
        return {**prepared, "versions_tail": versions_ledger_tail(repository.versions_path)}
    _commit_persona_mutation(repository, prepared, _PersonaCommitContext(path, document_existed, admission))
    committed_tail = versions_ledger_tail(repository.versions_path)
    result = _persona_batch_mutation_result(request, prepared)
    result["versions_tail"] = committed_tail
    return result


def _prepare_persona_batch_mutation(
    repository: PersonaRepository,
    request: PersonaBatchMutationRequest,
    previous: str,
) -> _PreparedPersonaMutation | dict[str, object]:
    previous_sha = _sha256_text(previous)
    if request.expected_sha256 and request.expected_sha256 != previous_sha:
        raise PersonaConflictError(
            f"persona changed: expected {request.expected_sha256}, current {previous_sha}"
        )
    # LLM: 迁移的版本账本前提核对在人格锁内：计划之后任何一次写入（含「删除后重添同文」这种
    #   正文 sha 恢复原值的情况）都会改变账本尾，这里直接拒绝，要求重新空跑。
    if request.expected_versions_tail:
        current_tail = versions_ledger_tail(repository.versions_path)
        if current_tail != request.expected_versions_tail:
            raise PersonaConflictError(
                "persona version ledger changed since the plan was taken"
            )
    working = previous
    operation_results: list[dict[str, object]] = []
    for operation in request.operations:
        if operation.expected_sha256 and operation.expected_sha256 != previous_sha:
            raise PersonaConflictError(
                f"persona changed: expected {operation.expected_sha256}, current {previous_sha}"
            )
        working, prior_content, next_entry_id, changed = _apply_operation_to_text(
            working,
            target=request.target,
            action=operation.action,
            content=operation.content,
            entry_id=operation.entry_id,
        )
        operation_results.append(
            {
                "action": operation.action,
                "entry_id": next_entry_id or operation.entry_id,
                "prior_content": prior_content,
                "content": operation.content
                if operation.action in {"add", "replace"}
                else "",
                "changed": changed,
            }
        )
    if working == previous:
        return {
            "ok": True,
            "changed": False,
            "action": "batch",
            "target": request.target,
            "operations": operation_results,
            "sha256": previous_sha,
            "version": repository._current_version(request.target, previous_sha),
        }
    if len(working.encode("utf-8")) > _MAX_PERSONA_FILE_BYTES:
        raise ValueError("persona file exceeds maximum size")
    next_sha = _sha256_text(working)
    version = repository._next_version(request.target)
    backup_path = repository._version_snapshot_path(request.target, version, next_sha)
    audit_operations = [
        {
            "action": operation.action,
            "entry_id": result["entry_id"],
            "source_quote": operation.source_quote,
            "changed": result["changed"],
        }
        for operation, result in zip(request.operations, operation_results, strict=True)
    ]
    record: dict[str, object] = {
        "target": request.target,
        "version": version,
        "sha256": next_sha,
        "previous_sha256": previous_sha,
        "source_quote": "",
        "confirmed": True,
        "created_at": time.time(),
        "backup_ref": str(backup_path.relative_to(repository.owner_home)),
        "action": "batch",
        "entry_id": "",
        "operations": audit_operations,
        "source": request.source,
    }
    baseline = _prepare_persona_baseline(repository, request.target, previous)
    return _PreparedPersonaMutation(
        previous=previous,
        previous_sha=previous_sha,
        next_text=working,
        next_sha=next_sha,
        prior_content="",
        next_entry_id="",
        version=version,
        backup_path=backup_path,
        record=record,
        operation_results=tuple(operation_results),
        baseline=baseline,
    )


# LLM: 直接调用准备口也必须复核受管锁；之后才按原CAS计算前像/后像，治理禁止时不写人格。
# 函数用途: 核对治理边界后完成CAS、版本和备份准备，防止绕过公开mutate。
def _prepare_persona_mutation(
    repository: PersonaRepository,
    request: PersonaMutationRequest,
    previous: str,
) -> _PreparedPersonaMutation | dict[str, object]:
    from ..user_space.managed_user_governance import require_managed_persona_write

    require_managed_persona_write(repository.owner_home, request.target, asdict(request))
    previous_sha = _sha256_text(previous)
    if request.expected_sha256 and request.expected_sha256 != previous_sha:
        raise PersonaConflictError(
            f"persona changed: expected {request.expected_sha256}, current {previous_sha}"
        )
    if request.action == "rollback":
        next_text, prior_content, next_entry_id = _prepare_persona_rollback(repository, request)
    else:
        next_text, prior_content, next_entry_id, changed = _apply_operation_to_text(
            previous,
            target=request.target,
            action=request.action,
            content=request.content,
            entry_id=request.entry_id,
        )
        if not changed:
            return _unchanged_persona_result(repository, request, previous_sha, next_entry_id)
    if len(next_text.encode("utf-8")) > _MAX_PERSONA_FILE_BYTES:
        raise ValueError("persona file exceeds maximum size")
    next_sha = _sha256_text(next_text)
    version = repository._next_version(request.target)
    backup_path = repository._version_snapshot_path(request.target, version, next_sha)
    record = _persona_version_record(
        repository, request, previous_sha, next_sha, version, backup_path, next_entry_id
    )
    baseline = _prepare_persona_baseline(repository, request.target, previous)
    return _PreparedPersonaMutation(
        previous=previous,
        previous_sha=previous_sha,
        next_text=next_text,
        next_sha=next_sha,
        prior_content=prior_content,
        next_entry_id=next_entry_id,
        version=version,
        backup_path=backup_path,
        record=record,
        baseline=baseline,
    )


# LLM: Version zero is materialized only alongside the first successful mutation for one target.
# 函数用途: 为首次 Persona 修改准备“修改前”快照，让新用户也能回滚，而不改变首个修改版仍为 1 的兼容语义。
def _prepare_persona_baseline(
    repository: PersonaRepository,
    target: str,
    previous: str,
) -> _PreparedPersonaBaseline | None:
    if repository.history(target):
        return None
    sha256 = _sha256_text(previous)
    backup_path = repository._version_snapshot_path(target, 0, sha256)
    return _PreparedPersonaBaseline(
        content=previous,
        sha256=sha256,
        backup_path=backup_path,
        record={
            "target": target,
            "version": 0,
            "sha256": sha256,
            "previous_sha256": sha256,
            "source_quote": "",
            "confirmed": True,
            "created_at": time.time(),
            "backup_ref": str(backup_path.relative_to(repository.owner_home)),
            "action": "baseline",
            "entry_id": "",
            "source": "system_baseline",
        },
    )


def _prepare_persona_rollback(
    repository: PersonaRepository,
    request: PersonaMutationRequest,
) -> tuple[str, str, str]:
    if request.rollback_version is None:
        if request.target != "user":
            raise ValueError("rollback_version is required")
        next_text = _resolve_user_pre_dream_rollback_content(repository)
    else:
        next_text = repository._content_for_version(request.target, request.rollback_version)
    scan_memory_content = _get_scan_memory_content()

    if not scan_memory_content(next_text).safe:
        raise PersonaSecurityError("rollback snapshot failed persona threat scan")
    return next_text, "", ""


def _resolve_user_pre_dream_rollback_content(repository: PersonaRepository) -> str:
    """Resolve the latest 1-step pre-dream USER.md snapshot via version ledger or verified backup."""
    rows = repository.history("user")
    dream_row: dict[str, object] | None = None
    for row in reversed(rows):
        if str(row.get("action") or "") == "consolidate" or str(row.get("source") or "") == "user_profile_dream":
            dream_row = row
            break
    if dream_row is None:
        raise PersonaEntryNotFoundError(
            "未找到 USER.md 做梦整合记录；请先用 history 查看历史版本号并传入 rollback_version。"
        )
    expected_prev_sha = str(dream_row.get("previous_sha256") or "")
    pre_dream_version = dream_row.get("pre_dream_version")
    if isinstance(pre_dream_version, (int, str)) and not isinstance(pre_dream_version, bool):
        try:
            ver_num = int(pre_dream_version)
        except ValueError:
            ver_num = None
        if ver_num is not None and ver_num >= 0:
            try:
                content = repository._content_for_version("user", ver_num)
                if not expected_prev_sha or _sha256_text(content) == expected_prev_sha:
                    return content
            except PersonaEntryNotFoundError:
                pass
    backup_root = repository.backups_dir.resolve(strict=False)
    pre_ref = str(dream_row.get("pre_dream_backup_ref") or "").strip()
    if pre_ref:
        raw_path = repository.owner_home / pre_ref
        if raw_path.is_symlink():
            raise PersonaSecurityError("persona pre-dream backup path must not be a symlink")
        resolved = raw_path.resolve(strict=False)
        try:
            resolved.relative_to(backup_root)
        except ValueError as exc:
            raise PersonaSecurityError("persona pre-dream backup path escapes owner backup root") from exc
        if resolved.is_file():
            content = resolved.read_text(encoding="utf-8")
            if expected_prev_sha and _sha256_text(content) != expected_prev_sha:
                raise PersonaSecurityError("persona pre-dream backup hash mismatch")
            return content
    if expected_prev_sha:
        for row in reversed(rows):
            if str(row.get("sha256") or "") == expected_prev_sha:
                ver_val = row.get("version")
                if isinstance(ver_val, int) and not isinstance(ver_val, bool):
                    return repository._content_for_version("user", ver_val)
        user_backups_dir = repository.backups_dir / "user"
        if user_backups_dir.is_dir() and not user_backups_dir.is_symlink():
            candidates = sorted(
                (p for p in user_backups_dir.glob("*.md") if p.is_file() and not p.is_symlink()),
                key=lambda item: item.name,
                reverse=True,
            )[:32]
            for path in candidates:
                content = path.read_text(encoding="utf-8")
                if _sha256_text(content) == expected_prev_sha:
                    return content
    raise PersonaEntryNotFoundError(
        "USER.md 整合前快照不可用或已被移除；请用 history 查看可用版本号并指定 rollback_version。"
    )


def _consolidate_user_profile_document(
    repository: PersonaRepository,
    admission: OwnerQuotaAdmission,
    *,
    consolidated_content: str,
    expected_sha256: str = "",
    expected_versions_tail: str = "",
    source: str = "user_profile_dream",
    pre_dream_backup_ref: str = "",
    dream_run_id: str = "",
    source_quote: str = "",
) -> dict[str, object]:
    """Commit consolidated USER.md under persona target lock, quota, threat scan, and dual CAS."""
    scan_memory_content = _get_scan_memory_content()

    text = str(consolidated_content or "")
    if text and not text.endswith("\n"):
        text = f"{text}\n"
    if len(text.encode("utf-8")) > _MAX_PERSONA_FILE_BYTES:
        raise ValueError("persona file exceeds maximum size")
    full_scan = scan_memory_content(text)
    if not full_scan.safe:
        raise PersonaSecurityError(f"PERSONA_DREAM_SECURITY_BLOCKED: {full_scan.reason()}")
    for raw_line in text.splitlines():
        if raw_line.strip():
            line_scan = scan_memory_content(raw_line)
            if not line_scan.safe:
                raise PersonaSecurityError(f"PERSONA_DREAM_SECURITY_BLOCKED: {line_scan.reason()}")
    safe_ref = str(pre_dream_backup_ref or "").strip()
    if safe_ref:
        raw_backup = repository.owner_home / safe_ref
        if raw_backup.is_symlink():
            raise PersonaSecurityError("pre_dream_backup_ref must not be a symlink")
        try:
            raw_backup.resolve(strict=False).relative_to(repository.backups_dir.resolve(strict=False))
        except ValueError as exc:
            raise PersonaSecurityError("pre_dream_backup_ref escapes owner backup root") from exc

    path = repository.path_for("user")
    with locked_json_path(path):
        if path.exists() and (path.is_symlink() or not path.is_file()):
            raise PersonaSecurityError("persona target must be a regular file")
        document_existed = path.exists()
        previous = path.read_text(encoding="utf-8") if document_existed else ""
        previous_sha = _sha256_text(previous)
        if expected_sha256 and expected_sha256 != previous_sha:
            raise PersonaConflictError(
                f"persona changed: expected {expected_sha256}, current {previous_sha}"
            )
        if expected_versions_tail:
            current_tail = versions_ledger_tail(repository.versions_path)
            if current_tail != expected_versions_tail:
                raise PersonaConflictError(
                    "persona version ledger changed since consolidation started"
                )
        next_sha = _sha256_text(text)
        if next_sha == previous_sha:
            return {
                "ok": True,
                "changed": False,
                "action": "consolidate",
                "target": "user",
                "sha256": previous_sha,
                "previous_sha256": previous_sha,
                "version": repository._current_version("user", previous_sha),
                "versions_tail": versions_ledger_tail(repository.versions_path),
                "dream_run_id": dream_run_id,
            }
        baseline = _prepare_persona_baseline(repository, "user", previous)
        if baseline is not None:
            pre_dream_version: int | None = 0
        else:
            existing_rows = repository.history("user")
            matched_ver: int | None = None
            for row in reversed(existing_rows):
                if str(row.get("sha256") or "") == previous_sha:
                    raw_ver = row.get("version")
                    if isinstance(raw_ver, int) and not isinstance(raw_ver, bool):
                        matched_ver = raw_ver
                        break
            pre_dream_version = matched_ver
        version = repository._next_version("user")
        backup_path = repository._version_snapshot_path("user", version, next_sha)
        record = {
            "target": "user",
            "version": version,
            "sha256": next_sha,
            "previous_sha256": previous_sha,
            "source_quote": str(source_quote or ""),
            "confirmed": True,
            "created_at": time.time(),
            "backup_ref": str(backup_path.relative_to(repository.owner_home)),
            "action": "consolidate",
            "entry_id": "",
            "source": str(source or "user_profile_dream"),
            "pre_dream_version": pre_dream_version,
            "pre_dream_backup_ref": safe_ref,
            "dream_run_id": str(dream_run_id or ""),
        }
        prepared = _PreparedPersonaMutation(
            previous=previous,
            previous_sha=previous_sha,
            next_text=text,
            next_sha=next_sha,
            prior_content="",
            next_entry_id="",
            version=version,
            backup_path=backup_path,
            record=record,
            baseline=baseline,
        )
        _commit_persona_mutation(
            repository,
            prepared,
            _PersonaCommitContext(path, document_existed, admission),
        )
        committed_tail = versions_ledger_tail(repository.versions_path)
    return {
        "ok": True,
        "changed": True,
        "action": "consolidate",
        "target": "user",
        "sha256": next_sha,
        "previous_sha256": previous_sha,
        "version": version,
        "pre_dream_version": pre_dream_version,
        "pre_dream_backup_ref": safe_ref,
        "backup_ref": str(backup_path.relative_to(repository.owner_home)),
        "versions_tail": committed_tail,
        "dream_run_id": str(dream_run_id or ""),
    }


def _unchanged_persona_result(
    repository: PersonaRepository,
    request: PersonaMutationRequest,
    previous_sha: str,
    next_entry_id: str,
) -> dict[str, object]:
    return {
        "ok": True,
        "changed": False,
        "action": request.action,
        "target": request.target,
        "entry_id": next_entry_id,
        "sha256": previous_sha,
        "version": repository._current_version(request.target, previous_sha),
    }


def _persona_version_record(
    repository: PersonaRepository,
    request: PersonaMutationRequest,
    previous_sha: str,
    next_sha: str,
    version: int,
    backup_path: Path,
    next_entry_id: str,
) -> dict[str, object]:
    return {
        "target": request.target,
        "version": version,
        "sha256": next_sha,
        "previous_sha256": previous_sha,
        "source_quote": request.source_quote,
        "confirmed": request.confirmed,
        "created_at": time.time(),
        "backup_ref": str(backup_path.relative_to(repository.owner_home)),
        "action": request.action,
        "entry_id": next_entry_id or request.entry_id,
        "source": request.source,
    }


# LLM: 来源摘要只消费严格加载诊断，调用方已经持目标和来源读锁。
# 函数用途: 拒绝不安全或不可读来源，并保留合法空文件的摘要口径。
def _agents_source_sha256(repository):
    snapshot = _load_agents_source_document(repository)
    if snapshot.diagnostic.state in {'security', 'io'}:
        raise PersonaRepositoryError(snapshot.diagnostic.detail or snapshot.diagnostic.state)
    return snapshot.diagnostic.sha256 or _sha256_text('')


# LLM: 绑定同一次目标锁下确定的路径、存在状态和配额准入，不可跨事务重用。
# 类用途: 将正文提交的目的地与准入上下文作为一个整体传递。
@dataclass(frozen=True)
class _PersonaCommitContext:
    path: Path
    document_existed: bool
    admission: OwnerQuotaAdmission


def _admit_persona_mutation(
    repository: PersonaRepository,
    context: _PersonaCommitContext,
    prepared: _PreparedPersonaMutation,
    original: bytes,
) -> None:
    admission, path = context.admission, context.path
    if prepared.record["target"] == "agents":
        enforce_agents_write_limit(prepared.previous, prepared.next_text, repository.prompt_max_chars)

    version_records = [prepared.record]
    changes = [
        OwnerQuotaChange(path, max(len(prepared.next_text.encode("utf-8")), len(original))),
        OwnerQuotaChange(prepared.backup_path, 2 * len(prepared.next_text.encode("utf-8")), append=True),
        OwnerQuotaChange(_persona_preimage_path(repository, prepared, original), 2 * len(original), append=True),
    ]
    if prepared.baseline is not None:
        version_records.insert(0, prepared.baseline.record)
        changes.append(
            OwnerQuotaChange(
                prepared.baseline.backup_path,
                2 * len(prepared.baseline.content.encode("utf-8")),
                append=True,
            )
        )
    version_blob = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        for record in version_records
    )
    changes.append(
        OwnerQuotaChange(
            repository.versions_path,
            2 * (len(version_blob.encode("utf-8")) + retained_ledger_bytes(repository.versions_path)),
            append=True,
        )
    )
    if admission.enabled:
        # 原峰值预留已包含暂存和原像。补报可能保留的实际路径，让结算同时计入字节、inode 和父目录项。
        captures = [(PersonaRecovery.LEDGER, repository.versions_path, repository.versions_path.parent),
                    (PersonaRecovery.SNAPSHOT, prepared.backup_path, prepared.backup_path.parent)]
        if prepared.baseline is not None:
            baseline = prepared.baseline.backup_path
            captures.append((PersonaRecovery.SNAPSHOT, baseline, baseline.parent))
        if not context.document_existed:
            captures.append((PersonaRecovery.BODY, path, path.parent / 'persona'))
        for kind, source, parent in captures:
            captured = parent / kind.directory_name(source.name) / 'captured'
            changes.append(OwnerQuotaChange(captured, 0, append=True))
    admission.check(changes)


# LLM: 只计算owner内按完整原始SHA去重的恢复路径，不将它加入成功版本账本。
# 函数用途: 给账外手工修改也留下可定位、不覆盖的真实前像。
def _persona_preimage_path(repository, prepared, original):
    return repository.backups_dir / prepared.record['target'] / 'preimages' / (hashlib.sha256(original).hexdigest() + '.md')


def _commit_persona_mutation(
    repository: PersonaRepository,
    prepared: _PreparedPersonaMutation,
    context: _PersonaCommitContext,
) -> None:
    path, document_existed = context.path, context.document_existed
    with planned_recovery_names(), snapshot_transaction() as snapshots, _persona_mutation_writer(
        repository, path, prepared.previous, document_existed,
    ) as write_content:
        original = write_content.original if document_existed else b''
        _admit_persona_mutation(repository, context, prepared, original)
        recovery = _retain_persona_preimage(repository, prepared, original)
        try:
            records = _write_persona_mutation_versions(repository, prepared)
            write_content(prepared.next_text)
            append_persona_versions(repository.versions_path, records, append_private_jsonl_records,
                                    validate=lambda: _verify_persona_commit(write_content, snapshots))
        except PersonaLedgerPublishedError:
            raise
        except Exception as error:
            _note_persona_preimage(error, repository, recovery)
            _restore_persona_mutation_files(path, prepared, (document_existed, snapshots), write_content)
            raise
        finally:
            _invalidate_persona_doc_cache(path)


def _retain_persona_preimage(repository, prepared, original):
    if not original:
        return None
    recovery = _persona_preimage_path(repository, prepared, original)
    write_version_snapshot(recovery, original.decode('utf-8'), retain_on_failure=True)
    return recovery


# LLM: 只报告已经发布的前像引用，不改变异常类别或把恢复材料当作成功版本。
# 函数用途: 让失败操作能定位自己保存的原始正文。
def _note_persona_preimage(error, repository, recovery):
    if recovery is not None:
        error.add_note(f'Persona recovery preimage: {recovery.relative_to(repository.owner_home)}')


# LLM: 新增与现存条目同键不同值时附 same_key_entries（按已提交正文计算）；没有时回执与旧版逐键相同。
# 函数用途: 生成单项画像变更回执。
def _persona_mutation_result(
    request: PersonaMutationRequest,
    prepared: _PreparedPersonaMutation,
) -> dict[str, object]:
    result: dict[str, object] = {
        "ok": True,
        "changed": True,
        "action": request.action,
        "target": request.target,
        "entry_id": prepared.next_entry_id or request.entry_id,
        "prior_content": prepared.prior_content,
        "content": request.content if request.action in {"add", "replace"} else "",
        "sha256": prepared.next_sha,
        "version": prepared.version,
        "backup_ref": prepared.record["backup_ref"],
    }
    same_key = _same_key_entries(prepared.next_text, request.target, request.content) if request.action == "add" else []
    if same_key:
        result["same_key_entries"] = same_key
    return result


# LLM: 批量里每个真正写入的 add 各自按整批提交后的正文附 same_key_entries；其余操作项不变。
# 函数用途: 生成批量画像变更回执。
def _persona_batch_mutation_result(
    request: PersonaBatchMutationRequest,
    prepared: _PreparedPersonaMutation,
) -> dict[str, object]:
    operations: list[dict[str, object]] = []
    for operation, row in zip(request.operations, prepared.operation_results, strict=True):
        same_key = (_same_key_entries(prepared.next_text, request.target, operation.content)
                    if operation.action == "add" and row.get("changed") else [])
        operations.append({**row, "same_key_entries": same_key} if same_key else row)
    return {
        "ok": True,
        "changed": True,
        "action": "batch",
        "target": request.target,
        "operations": operations,
        "sha256": prepared.next_sha,
        "version": prepared.version,
        "backup_ref": prepared.record["backup_ref"],
    }


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# LLM: 「版本账本尾」= 文件字节长度 + 最后一条非空记录的 sha256；任何一次追加（哪怕正文 sha
#   恢复原值）都会改变它，用于迁移删除前的锁内前提核对。文件缺失返回空串（无账本可核对）。
# 函数用途: 与发布共用路径锁计算完整账本尾部指纹，不采样发布空窗。
def versions_ledger_tail(path: Path) -> str:
    with versions_lock(path):
        image = _ledger_image(path)
        if image is None:
            return ""
        data = image[1]
    lines = [line for line in data.splitlines() if line.strip()]
    last = lines[-1] if lines else b""
    return f"{len(data)}:{hashlib.sha256(last).hexdigest()}"


def persona_entry_id(target: str, content: str) -> str:
    digest = hashlib.sha256(f"{target}\0{content}".encode()).hexdigest()[:16]
    return f"persona-{digest}"


def _without_persona_comments(text: str) -> str:
    # 保留行号，条目 ID 仍由可编辑的原行计算。截断在注释中时不展示剩余注释。
    return re.sub(r"<!--.*?(?:-->|\Z)", lambda match: "\n" * match[0].count("\n"), text, flags=re.DOTALL)


def _persona_entries_from_text(text: str, target: str, *, hide_comments: bool = False) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    lines = text.splitlines()
    visible = _without_persona_comments(text).splitlines() if hide_comments and "<!--" in text else lines
    for original, line in zip(lines, visible, strict=False):
        stripped = line.strip()
        if not stripped.startswith("- ") or not original.strip().startswith("- "):
            continue
        content = stripped[2:].strip()
        if _is_empty_persona_template_content(content):
            continue
        if content:
            entries.append({"entry_id": persona_entry_id(target, original.strip()[2:].strip()), "content": content})
    return entries


def _persona_entries_for_output(
    text: str,
    target: str,
) -> list[dict[str, str | bool]]:
    """Return model-visible entries without replaying poisoned source text."""

    scan_memory_content = _get_scan_memory_content()
    entries: list[dict[str, str | bool]] = []
    for entry in _persona_entries_from_text(text, target, hide_comments=target == "soul"):
        content = entry["content"]
        if scan_memory_content(content).safe:
            entries.append(entry)
            continue
        entries.append(
            {
                "entry_id": entry["entry_id"],
                "content": "[BLOCKED unsafe persona entry]",
                "blocked": True,
            }
        )
    return entries


def _apply_operation_to_text(
    existing: str,
    *,
    target: str,
    action: str,
    content: str,
    entry_id: str,
) -> tuple[str, str, str, bool]:
    if action in {"add", "replace"}:
        content = str(content or "").strip()
        if not content:
            raise ValueError("persona content is required")
        scan = _get_scan_memory_content()(content)
        if not scan.safe:
            raise PersonaSecurityError(scan.reason())
    entries = _persona_entries_from_text(existing, target)
    if action == "add":
        next_id = persona_entry_id(target, content)
        if any(row["entry_id"] == next_id for row in entries):
            return existing, "", next_id, False
        filled = _fill_matching_empty_persona_slot(existing, content)
        if filled is not None:
            return filled, "", next_id, True
        separator = "" if not existing or existing.endswith("\n") else "\n"
        return f"{existing}{separator}- {content}\n", "", next_id, True
    lines = existing.splitlines(keepends=True)
    match_index = -1
    prior_content = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        candidate = stripped[2:].strip()
        if persona_entry_id(target, candidate) == entry_id:
            match_index = index
            prior_content = candidate
            break
    if match_index < 0:
        raise PersonaEntryNotFoundError(entry_id)
    if action == "remove":
        del lines[match_index]
        return "".join(lines), prior_content, entry_id, True
    newline = "\n" if lines[match_index].endswith("\n") else ""
    lines[match_index] = f"- {content}{newline}"
    return "".join(lines), prior_content, persona_entry_id(target, content), True


def _fill_matching_empty_persona_slot(existing: str, content: str) -> str | None:
    """Fill an existing ``- key:`` template slot instead of appending a duplicate key."""

    incoming = _persona_key_value(content)
    if incoming is None or not incoming[1]:
        return None
    incoming_key = incoming[0].casefold()
    lines = existing.splitlines(keepends=True)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        current = _persona_key_value(stripped[2:].strip())
        if current is None or current[0].casefold() != incoming_key:
            continue
        if current[1] and current[1] not in _LEGACY_TEMPLATE_PLACEHOLDER_VALUES:
            continue
        indentation = line[: len(line) - len(line.lstrip())]
        newline = "\n" if line.endswith("\n") else ""
        lines[index] = f"{indentation}- {content}{newline}"
        return "".join(lines)
    return None


def _persona_key_value(content: str) -> tuple[str, str] | None:
    positions = [position for separator in (":", "：") if (position := content.find(separator)) >= 0]
    if not positions:
        return None
    position = min(positions)
    key = content[:position].strip()
    if not key:
        return None
    return key, content[position + 1 :].strip()


# LLM: 只看 USER.md 的 add：同键（casefold）且值不同的现存非空条目照实列出，不自动覆盖（同键多值可能都成立）。
#   预览与 list 同一安全扫描，不安全原文只给占位；最多列 _SAME_KEY_ENTRIES_MAX_ENTRIES 条。
# 函数用途: 返回正文里与新增条目同键但值不同的其它条目（entry_id + 单行预览）。
def _same_key_entries(text: str, target: str, content: str) -> list[dict[str, str]]:
    incoming = _persona_key_value(str(content or "").strip()) if target == "user" else None
    if incoming is None or not incoming[1]:
        return []
    scan_memory_content = _get_scan_memory_content()

    key = incoming[0].casefold()
    rows: list[dict[str, str]] = []
    for entry in _persona_entries_from_text(text, target):
        current = _persona_key_value(entry["content"])
        if current is None or current[0].casefold() != key or current[1] == incoming[1]:
            continue
        safe = scan_memory_content(entry["content"]).safe
        preview = " ".join(entry["content"].split())[:_SAME_KEY_PREVIEW_MAX_CHARS] if safe else "[BLOCKED unsafe persona entry]"
        rows.append({"entry_id": entry["entry_id"], "preview": preview})
        if len(rows) >= _SAME_KEY_ENTRIES_MAX_ENTRIES:
            break
    return rows


def _sanitize_persona_text(content: str) -> tuple[str, int]:
    scan_memory_content = _get_scan_memory_content()
    lines: list[str] = []
    blocked = 0
    for line in content.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("- ") and _is_empty_persona_template_content(
            stripped[2:].strip()
        ):
            continue
        scan = scan_memory_content(line)
        if scan.safe:
            lines.append(line)
            continue
        blocked += 1
        suffix = "\n" if line.endswith("\n") else ""
        pattern_ids = ",".join(finding.pattern_id for finding in scan.findings[:4])
        lines.append(f"[BLOCKED persona line: {pattern_ids}]{suffix}")
    return "".join(lines), blocked


def _is_empty_persona_template_content(content: str) -> bool:
    key_value = _persona_key_value(content)
    if key_value is None:
        return False
    value = key_value[1]
    return not value or value in _LEGACY_TEMPLATE_PLACEHOLDER_VALUES


# LLM: 预算含标记；人格默认标记不变，Owner信封可传宿主标记复用；多行/规则行只选完整行，单行无规则前缀才字符兜底。
# 函数用途: 在硬上限内保留提示首尾完整规则；极小预算宁缺正文，原文件不受影响。
def _bounded_prompt_content(
    content: str, max_chars: int, *,
    marker: str = "\n[... persona content truncated by configured prompt budget ...]\n",
) -> tuple[str, bool]:
    max_chars = max(0, max_chars)
    if len(content) <= max_chars:
        return content, False
    if max_chars < len(marker):
        return "", True
    budget = max_chars - len(marker)
    if "\n" not in content and not content.lstrip().startswith("- "):
        head = int(budget * 0.75)
        tail = budget - head
        return content[:head] + marker + (content[-tail:] if tail else ""), True
    lines = content.splitlines(keepends=True)
    head_limit = int(budget * 0.75)
    if len(lines) > 1 and len(lines[-1]) <= budget and (len(lines[0]) > budget or len(lines[0]) + len(lines[-1]) <= budget):
        head_limit = min(head_limit, budget - len(lines[-1]))
    head_lines: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        limit = budget if idx == 0 and not head_lines and len(line) <= budget else head_limit
        if used + len(line) > limit:
            break
        head_lines.append(line)
        used += len(line)
    tail_lines: list[str] = []
    for line in reversed(lines[len(head_lines):]):
        if used + len(line) > budget:
            break
        tail_lines.append(line)
        used += len(line)
    tail_lines.reverse()
    if not head_lines and not tail_lines:
        return "", True
    return "".join(head_lines) + marker + "".join(tail_lines), True


# LLM: 仅默认AGENTS、精确原始字节SHA、没有任何AGENTS专属账本记录时给新工厂视图；不写原文/版本/审批记录。
# 函数用途: 保守识别未修改出厂种子；用户定制、AGENTS历史账本或无法核实的状态均原样显示。
def _factory_agents_prompt(repository, raw: str, raw_sha256: str) -> str:
    candidate = factory_agents_seed_for_sha256(raw_sha256)
    if candidate is None or repository.paths["agents"] != repository.owner_home / "AGENTS.md":
        return raw
    if repository.versions_path.parent.is_symlink():
        return raw
    for ledger in (repository.versions_path.parent / "agents_source.json",):
        try:
            ledger.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return raw
        return raw
    try:
        with versions_lock(repository.versions_path):
            return candidate if _only_other_persona_history(repository.versions_path) else raw
    except OSError:
        return raw


# LLM: Strict ledger reads fail closed; USER/SOUL history cannot revoke unchanged factory AGENTS projection.
# 函数用途: 区分无关人格历史与AGENTS历史，不将坏账本当空账本。
def _only_other_persona_history(path: Path) -> bool:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate ledger key")
            result[key] = value
        return result

    try:
        image = _ledger_image(path)
        if image is None:
            return True
        rows = [
            json.loads(line, object_pairs_hook=unique_object)
            for line in image[1].decode("utf-8").splitlines()
            if line.strip()
        ]
        return bool(rows) and all(
            isinstance(row, dict)
            and isinstance(row.get("target"), str)
            and row.get("target") in {"user", "soul"}
            for row in rows
        )
    except (OSError, UnicodeError, ValueError, TypeError):
        return False


__all__ = [
    "PersonaBatchMutationRequest",
    "PersonaConflictError",
    "PersonaDocumentSnapshot",
    "PersonaEntryNotFoundError",
    "PersonaLoadDiagnostic",
    "PersonaMutationRequest",
    "PersonaMutationFence",
    "PersonaOperationSupersededError",
    "PersonaRepository",
    "PersonaRepositoryError",
    "PersonaSecurityError",
    "persona_entry_id",
    "versions_ledger_tail",
]


@contextmanager
def _persona_mutation_writer(repository: PersonaRepository, path: Path, previous: str, document_existed: bool):
    source = repository.agents_source
    if source is None or path != source.default_path:
        from .persona_body_transaction import persona_body_writer
        with persona_body_writer(path, previous, document_existed) as writer:
            yield writer
        return
    if not document_existed:
        from .agents_source_create import missing_default_writer
        with missing_default_writer(source, path, previous) as writer:
            yield writer
        return
    from .agents_source_local import default_persona_writer
    with default_persona_writer(source, path, previous) as writer:
        yield writer


# LLM: 新快照及首次基线写入顺序不变；写入器登记排他创建身份，失败按实际归属回滚。
# 函数用途: 提交当前Persona操作的版本快照并交回同批账本记录。
def _write_persona_mutation_versions(repository: PersonaRepository, prepared: _PreparedPersonaMutation) -> list[dict]:
    records = []
    target = str(prepared.record["target"])
    if prepared.baseline is not None:
        repository._write_version_snapshot(target, 0, prepared.baseline.sha256, prepared.baseline.content)
        records.append(prepared.baseline.record)
    repository._write_version_snapshot(target, prepared.version, prepared.next_sha, prepared.next_text)
    records.append(prepared.record)
    return records


# LLM: 三种正文写入器都提供身份/字节核验；快照核验也覆盖复用的既有对象。
# 函数用途: 在私有账本已写好后，最后复核即将登记的正文和快照。
def _verify_persona_commit(writer, snapshots):
    writer.verify()
    verify_snapshots(snapshots)


def _restore_persona_mutation_files(path: Path, prepared: _PreparedPersonaMutation, state: tuple, write_content) -> None:
    try:
        write_content.restore()
    finally:
        _invalidate_persona_doc_cache(path)
        rollback_snapshots(state[1])


# 函数用途: 采样影响出厂AGENTS投影的来源配置与版本账本指纹；任一状态处于2秒窗口内或不可核验时返回None以跳过缓存。
def _agents_factory_cache_stamp(repository: PersonaRepository) -> tuple[object, ...] | None:
    if repository.paths["agents"] != repository.owner_home / "AGENTS.md":
        return ("non_default_path",)
    persona_dir = repository.versions_path.parent
    try:
        dir_info = persona_dir.lstat()
    except FileNotFoundError:
        return ("no_persona_dir",)
    except OSError:
        return None
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        return None
    try:
        src_info = (persona_dir / "agents_source.json").lstat()
    except FileNotFoundError:
        src_part: tuple[object, ...] = ("missing",)
    except OSError:
        return None
    else:
        if not cache_entry_trustworthy(max(src_info.st_mtime_ns, src_info.st_ctime_ns)):
            return None
        src_part = ("present", cache_stat_signature(src_info))
    try:
        versions_info = repository.versions_path.lstat()
    except FileNotFoundError:
        versions_part: tuple[object, ...] = ("missing",)
    except OSError:
        return None
    else:
        if not stat.S_ISREG(versions_info.st_mode) or versions_info.st_nlink != 1:
            return None
        if not cache_entry_trustworthy(max(versions_info.st_mtime_ns, versions_info.st_ctime_ns)):
            return None
        versions_part = ("present", cache_stat_signature(versions_info))
    return ("default_path", (dir_info.st_dev, dir_info.st_ino), src_part, versions_part)


# LLM: 调用者持目标锁；原始字节摘要只用于已知工厂投影，诊断/CAS保留旧换行口径，来源服务仍走原同步。
# 函数用途: 在一致原件上安全加载并可选投影工厂种子，并返回实际读取FD的stat身份供缓存一致性核验。
def _load_persona_unlocked_with_stat(self, target: str) -> tuple[PersonaDocumentSnapshot, os.stat_result | None]:
    if target == "agents" and self.agents_source is not None:
        return _load_agents_source_document(self), None
    try:
        path = self.path_for(target)
    except PersonaSecurityError as exc:
        return _empty_persona_snapshot(target, "security", str(exc)), None
    try:
        lstat_info = path.lstat()
    except FileNotFoundError:
        return _empty_persona_snapshot(target, "missing"), None
    except OSError as exc:
        return _empty_persona_snapshot(target, "io", str(exc)), None
    if stat.S_ISLNK(lstat_info.st_mode) or not stat.S_ISREG(lstat_info.st_mode):
        return _empty_persona_snapshot(target, "security", "persona source must be a regular file, not a symlink"), None
    if lstat_info.st_size > _MAX_PERSONA_FILE_BYTES:
        return _empty_persona_snapshot(target, "security", "persona source exceeds guarded file-size limit", int(lstat_info.st_size)), None
    if getattr(type(path), "read_bytes", None) is not _STDLIB_PATH_READ_BYTES:
        try:
            data = path.read_bytes()
            if len(data) > _MAX_PERSONA_FILE_BYTES:
                return _empty_persona_snapshot(target, "security", "persona source exceeds guarded file-size limit", len(data)), None
            post_fstat = path.lstat()
            raw = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError) as exc:
            return _empty_persona_snapshot(target, "io", str(exc)), None
        pre_fstat = lstat_info
    else:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return _empty_persona_snapshot(target, "missing"), None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EMLINK}:
                return _empty_persona_snapshot(target, "security", "persona source must be a regular file, not a symlink"), None
            return _empty_persona_snapshot(target, "io", str(exc)), None
        try:
            with os.fdopen(fd, "rb") as handle:
                pre_fstat = os.fstat(handle.fileno())
                if not stat.S_ISREG(pre_fstat.st_mode):
                    return _empty_persona_snapshot(target, "security", "persona source must be a regular file, not a symlink"), None
                if pre_fstat.st_size > _MAX_PERSONA_FILE_BYTES:
                    return _empty_persona_snapshot(target, "security", "persona source exceeds guarded file-size limit", int(pre_fstat.st_size)), None
                data = read_at_most(handle, _MAX_PERSONA_FILE_BYTES + 1)
                if len(data) > _MAX_PERSONA_FILE_BYTES:
                    return _empty_persona_snapshot(target, "security", "persona source exceeds guarded file-size limit", len(data)), None
                post_fstat = os.fstat(handle.fileno())
            raw = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError) as exc:
            return _empty_persona_snapshot(target, "io", str(exc)), None
    read_stat = post_fstat if cache_stat_signature(pre_fstat) == cache_stat_signature(post_fstat) else None
    projected = _factory_agents_prompt(self, raw, hashlib.sha256(data).hexdigest()) if target == "agents" else raw
    snapshot = _loaded_persona_snapshot(target, raw, post_fstat, getattr(self, "_explicit_prompt_max_chars", self.prompt_max_chars), prompt_content=projected)
    return snapshot, read_stat


# LLM: 调用者持目标锁；原始字节摘要只用于已知工厂投影，诊断/CAS保留旧换行口径，来源服务仍走原同步。
# 函数用途: 在一致原件上安全加载并可选投影工厂种子，不修改文件或重复取锁。
def _load_persona_unlocked(self, target: str) -> PersonaDocumentSnapshot:
    return _load_persona_unlocked_with_stat(self, target)[0]


# LLM: 保持缺失/拒绝/I/O诊断不返回正文，尺寸字段只在已读stat时提供。
# 函数用途: 共用人格读取失败的空正文投影。
def _empty_persona_snapshot(target, state, detail="", byte_count=0):
    diagnostic = PersonaLoadDiagnostic(target=target, state=state, detail=detail, bytes=byte_count)
    return PersonaDocumentSnapshot(target, "", diagnostic)


def _persona_runtime_snapshot(self) -> dict[str, object]:
    """Project guarded Persona load health without content or private paths."""

    try:
        snapshots = self.snapshot()
        targets = []
        for target in ("agents", "soul", "user"):
            diagnostic = snapshots[target].diagnostic
            targets.append(
                {
                    "target": target,
                    "state": diagnostic.state,
                    "truncated": diagnostic.truncated,
                    "blocked_lines": diagnostic.blocked_lines,
                    "version": self._current_version(target, diagnostic.sha256),
                }
            )
    except Exception as exc:
        return {
            "state": "unavailable",
            "health": "unavailable",
            "targets": [],
            "load_error_codes": [type(exc).__name__],
        }
    degraded = any(row["state"] not in {"ok", "missing"} for row in targets)
    return {
        "state": "available",
        "health": "degraded" if degraded else "healthy",
        "targets": targets,
        "confirmation_required": ["soul"],
        "autonomous_targets": ["user"],
        "versioned": True,
    }


# LLM: 诊断/CAS绑定原文，显式预算裁剪提示视图，默认保留合法全量规则并记录软预算诊断。
# 函数用途: 将原件及可选工厂视图转换为有界提示与可追溯诊断。
def _loaded_persona_snapshot(target, raw, stat, prompt_max_chars, *, prompt_content=None):
    sha256 = _sha256_text(raw)
    projected = raw if prompt_content is None else prompt_content
    sanitized, blocked = _sanitize_persona_text(projected)
    content, truncated = (sanitized, False) if prompt_max_chars is None else _bounded_prompt_content(sanitized, prompt_max_chars)
    state = "blocked" if blocked else ("truncated" if truncated else "ok")
    details = [f"factory_seed:v{FACTORY_AGENTS_SEED_VERSION}; original_preserved"] if projected != raw else []
    if prompt_max_chars is None and len(sanitized) > _DEFAULT_PROMPT_MAX_CHARS:
        details.append(f"over_soft_budget:{_DEFAULT_PROMPT_MAX_CHARS}")
    return PersonaDocumentSnapshot(
        target,
        content,
        PersonaLoadDiagnostic(
            target=target,
            state=state,
            sha256=sha256,
            bytes=int(stat.st_size),
            chars=len(raw),
            truncated=truncated,
            blocked_lines=blocked,
            detail="; ".join(details),
        ),
    )


# LLM: 仅AGENTS来源服务的本地读者需要来源SH边界；调用方已持目标锁，绝不反向获取它。
# 函数用途: 列表与摘要跟原生来源写者同步，普通USER/SOUL保持原锁合同。
@contextmanager
def _persona_source_read_boundary(repository, target):
    if target != 'agents' or repository.agents_source is None:
        yield
        return
    with source_read_boundary(repository.owner_home):
        yield
