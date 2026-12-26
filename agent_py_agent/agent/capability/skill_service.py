# LLM: 原全局 Skill 根与独立能力包分别装配到同一快照，不能把私有资源目录交给递归 Skill 扫描或名称去重。
# 模块用途: 用同一份正文建立快照；进程仅共享builtin/shared的冻结发现结果，Owner策略仍单独计算。
from __future__ import annotations

"""Single owner-scoped Skill discovery, policy, cache, and snapshot service."""

import errno
import hashlib
import json
import os
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError, Future
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from weakref import WeakValueDictionary

from ..common import step_looks
from ..common.cache_freshness import CACHE_TRUST_AGE_SECONDS, cache_entry_trustworthy
from ..common.nofollow_fs import NoFollowPathError, read_bytes_beneath
from ..common.step_looks import step_real_path
from ..contracts.gates.skill_guard import SkillGuardRequest, evaluate_skill_guard_gate
from ..settings.defaults import owner_agent_slot_count
from ..user_space.owner_policy import EffectiveOwnerPolicy
from .package_snapshot import CapabilityPackageSnapshot
from .skill_learning_versions import VerifiedSkillStats
from .skill_learning_versions import (
    learning_recommendation_projection as _DEFAULT_LEARNING_PROJECTION,
)
from .skill_learning_versions import (
    learning_state_fingerprint as _DEFAULT_LEARNING_FINGERPRINT,
)
from .skill_snapshot import (
    SkillLoadError,
    SkillSnapshot,
    SkillSnapshotEntry,
    freeze_snapshot_entry,
    skill_content_sha256,
)
from .skills import (
    MAX_SKILL_BYTES,
    SkillCard,
    _as_list,
    _has_frontmatter,
    read_skill_text,
    skill_catalog_roots,
    skill_enabled,
    split_skill_frontmatter,
)

try:
    from ..common import cache_capacity
except ImportError:
    # R0 尚未合入时沿用已有并发容量计算；合入后只消费它的统一推导口。
    cache_capacity = None

# 扫描技能目录的最大深度，防止递归过深。
_MAX_SCAN_DEPTH = 6
# 每个根目录下最多收录的技能个数。
_MAX_SKILLS_PER_ROOT_COUNT = 2000
# 技能名最大字符数。
_NAME_MAX_CHARS = 128
# 技能描述最大字符数。
_DESCRIPTION_MAX_CHARS = 1024
_PROCESS_SKILL_DIR_CACHE: dict[tuple[str, str], SkillManifestItem] = {}
_PROCESS_BUILTIN_ROOT_CACHE: dict[tuple, _SkillTreeState] = {}
# 公开根（builtin/shared）最近一次完整发现的清单，全进程各用户的服务共用；与服务自己的清单一样只在签名分量相同时可用。
_PROCESS_PUBLIC_MANIFESTS: dict[SkillRoot, _RootManifest] = {}
_PROCESS_SKILL_CACHE_LOCK = threading.RLock()
# 服务内发现入口：服务调用 _build_manifest 时设置，按根合流发现并复用未变私有目录；直接调用时为空，行为不变。
_SERVICE_ROOT_DISCOVERY: ContextVar[Callable[[SkillRoot], tuple[list, list]] | None] = ContextVar(
    "skill_service_root_discovery", default=None)
# 进程内单技能目录元数据缓存的最大条目数上限。
_PROCESS_SKILL_CACHE_MAX_ENTRIES = 1024
# 进程内单技能目录元数据缓存的最大累计字节上限。
_PROCESS_SKILL_CACHE_MAX_BYTES = 16 * 1024 * 1024
# 进程内内置技能根树状态缓存的最大根目录条目数上限。
_PROCESS_ROOT_CACHE_MAX_ENTRIES = 128
# 进程内内置技能根树状态缓存允许记录的最大路径总数上限。
_PROCESS_ROOT_CACHE_MAX_PATHS = 65536
# 未登记容量时沿用现有配置默认值，不再新增一份数值配置。
_SERVICE_CACHE_MAX_ENTRIES = owner_agent_slot_count(None)
# 旧宿主可替换 guard 读口；这类显式钩子继续保留原来的即时复核语义。
_STATIC_SKILL_GUARD = evaluate_skill_guard_gate
# 进程级公开技能代次：管理员刷新或索引重建时递增；各服务下一次发现时比对，不同则立即复核 builtin/shared 根。
_public_skill_generation = 0
# 由管理员刷新同一套遍历与已核验读口管理的公开受管技能来源。
_PUBLIC_SKILL_SOURCES = frozenset({"builtin", "shared"})
_DEFAULT_REALPATH = os.path.realpath


# LLM: 只清可重建的公开进程缓存并递增代次，不遍历各服务；服务私有状态在下一次发现时按代次自行复核公开根，
#   磁盘未变则签名不变、仍复用原快照（提示词逐字节不变），变了则下一轮即可见，不等可信时间窗。
# 函数用途: 让所有活跃 SkillsService 在下一轮重新核对共享/内置技能根，返回新代次。
def bump_public_skill_generation() -> int:
    global _public_skill_generation
    with _PROCESS_SKILL_CACHE_LOCK:
        _public_skill_generation += 1
        _PROCESS_BUILTIN_ROOT_CACHE.clear()
        _PROCESS_SKILL_DIR_CACHE.clear()
        _PROCESS_PUBLIC_MANIFESTS.clear()
        return _public_skill_generation


# LLM: 根路径与来源共同参与发现优先级和缓存身份；该值对象不自行解析路径或授予读取权限。
# 类用途: 用不可变记录传递一个 Skill 扫描根及其来源标记。
@dataclass(frozen=True)
class SkillRoot:
    path: Path
    source: str


# LLM: 正文/hash/磁盘开关同次冻结；公开目录可附不可变卡片与guard错误，绝不缓存Owner enabled策略。
#   frozen_entry/freeze_error 是同一版本按磁盘开关冻结资产绑定的结果；为空时快照构造照原规则冻结。
# 类用途: 保存可共享的发现事实，原有位置构造参数保持兼容。
@dataclass(frozen=True)
class SkillManifestItem:
    root: SkillRoot
    path: Path
    text: str
    content_sha256: str
    enabled: bool = True
    parsed_entry: SkillSnapshotEntry | None = None
    load_error: SkillLoadError | None = None
    frozen_entry: SkillSnapshotEntry | None = None
    freeze_error: SkillLoadError | None = None


# 完整目录清单、摘要及校验时刻同次冻结；短窗口外仍按原目录稳定性规则复核。
@dataclass(frozen=True)
class _SkillTreeState:
    stats: tuple[tuple, ...]
    digest: str
    settled: bool = False
    validated_at: float = 0.0
    revision: tuple | None = None


# LLM: part 是该根在根集合签名里的完整分量(路径/来源 + 全部后代 stat 摘要或不可变代次)，一致才可复用。
#   keyed 只给私有根：Skill 目录 → (目录身份, 已解析并冻结的条目)，根变化时只重读身份变了的目录。发布后不再修改。
# 类用途: 保存单个 Skill 根的发现条目、错误与可复用的目录身份。
@dataclass(frozen=True)
class _RootManifest:
    part: bytes
    items: tuple[SkillManifestItem, ...]
    errors: tuple[SkillLoadError, ...]
    keyed: dict[str, tuple[tuple[str, str], SkillManifestItem]]
    complete: bool = True


# LLM: 公开受管根本身本轮无法枚举(EIO/EACCES 等)是可重试结果：带本轮 SKILL_READ_FAILED，不得按健康签名登记。
#   根以下某个目录或条目枚举失败(SKILL_READ_FAILED)同样是不完整结果：partial 带本轮已读到的条目与全部错误，
#   照常返回但不登记、不确认公开代次，下一次调用重扫。
# 类用途: 标记一次不完整的公开根发现：整根失败时服务沿用该根上一份完整条目，部分失败时用本轮部分结果，并在下一次调用重扫。
class _RootScanIncomplete(Exception):
    # 函数用途: 保存本轮不完整发现的结构化错误；partial 为根以下部分枚举失败时本轮的条目与错误。
    def __init__(
        self, error: SkillLoadError,
        partial: tuple[tuple[SkillManifestItem, ...], tuple[SkillLoadError, ...]] | None = None,
    ) -> None:
        super().__init__(error.message)
        self.error = error
        self.partial = partial


class _BoundedTreeCache(OrderedDict[str, tuple[tuple, _SkillTreeState]]):
    """只保存容量参数，避免目录树经闭包反向持有整份技能服务。"""

    def __init__(self, cache_entries: int | None = None) -> None:
        super().__init__()
        self._explicit = cache_entries if type(cache_entries) is int and cache_entries > 0 else None
        self._floor = self._explicit or _SERVICE_CACHE_MAX_ENTRIES

    def capacity_provider(self) -> int:
        if self._explicit is not None:
            return self._explicit
        return cache_capacity.owner_agents(self._floor) if cache_capacity is not None else self._floor


# LLM: 一个服务是 prompt、工具与子代理的唯一快照来源；能力包提供者只给原安装事实的投影，不给私有扫描根。
# 类用途: 汇集用户可用方法与能力包，固定逐轮身份并在来源变化后重建缓存。
class SkillsService:
    """Owns the one Skill catalog used by prompts, tools, and subagents."""

    # LLM: provider逐次取事实；首次构造不强制丢弃进程公开缓存，显式clear/force则重读正文与guard。
    # 函数用途: 绑定 owner 策略、工作区和可选内容包发现来源。
    def __init__(
        self,
        *,
        home_paths: object,
        workspace_root: str | Path,
        policy_provider: Callable[[], EffectiveOwnerPolicy],
        plugin_roots: Callable[[], Iterable[tuple[Path, str]]] | None = None,
        package_provider: Callable[[], Iterable[CapabilityPackageSnapshot]] | None = None,
        learning_recommended_limit_provider: Callable[[], int] | None = None,
        cache_entries: int | None = None,
        learning_explore_percent_provider: Callable[[], int] | None = None,
    ) -> None:
        self.home_paths = home_paths
        self.learning_recommended_limit_provider = learning_recommended_limit_provider or (lambda: 50)
        self.learning_explore_percent_provider = learning_explore_percent_provider or (lambda: 0)
        # 已启用插件自带的 Skill 目录（来源 plugin:<ID>）；每次快照都重新读取，停用后下一轮自然消失
        self.plugin_roots = plugin_roots
        self.package_provider = package_provider
        self.workspace_root = step_real_path(Path(workspace_root).expanduser())
        self.policy_provider = policy_provider
        self._extra_roots: tuple[Path, ...] = ()
        # 缺失的工作区根不参与身份，相同技能树共用一份内容，工作区仅在出口绑定。
        self._cache: OrderedDict[tuple[str, str], tuple[str, str, tuple[SkillRoot, ...], SkillSnapshot]] = OrderedDict()
        # _manifest_cache 是最近一次使用的 (roots, signature, manifest, errors)。
        self._manifest_cache: tuple | None = None
        # 内容缓存和清单缓存共同持有根引用，最后一个引用释放时回收该根的发现结果。
        self._roots: OrderedDict[SkillRoot, _RootManifest] = OrderedDict()
        self._manifests: OrderedDict[tuple[SkillRoot, ...], tuple] = OrderedDict()
        self._root_refs: dict[SkillRoot, tuple[SkillRoot, int]] = {}
        self._contents: dict[str, SkillSnapshot] = {}
        self._content_refs: dict[str, int] = {}
        self._root_states = _BoundedTreeCache(cache_entries)
        # 兼容已有宿主观察口，只有 _root_states 持有真实状态。
        self._trees = self._root_states
        # 弱引用保留在途工作区投影的对象身份，历史工作区不再占内容缓存槽。
        self._workspace_snapshots: WeakValueDictionary[tuple[str, str], SkillSnapshot] = WeakValueDictionary()
        # 同键发现/快照构建合流；换代(clear/force/改根)后开始的构建才登记结果。
        self._builds: dict[tuple, Future] = {}
        self._generation = 0
        # 本服务已核对到的进程公开技能代次；落后时下一次发现复核 builtin/shared 根。
        self._public_generation = _public_skill_generation
        self._force_manifest_reload = False
        self._learning_state: str | None = None
        self._learning_policy: tuple[int, int] | None = None
        self._learning_selection: str | None = None
        self._resolved_anchors: OrderedDict[str, tuple[str, Path]] = OrderedDict()
        self._lock = threading.RLock()

    @property
    def _capacity(self) -> int:
        return self._root_states.capacity_provider()

    # LLM: 新根集合须同时清除快照与stat缓存，不能跨来源复用旧manifest。
    # 函数用途: 设置宿主额外根并使发现缓存失效。
    def set_extra_roots(self, roots: Iterable[str | Path]) -> None:
        normalized = tuple(
            Path(root).expanduser().resolve(strict=False)
            for root in roots
            if str(root or "").strip()
        )
        with self._lock:
            self._extra_roots = normalized
            self._reset_locked()

    # LLM: 显式clear使下一次发现绕过公开进程结果，不影响其它Owner策略或主动扫描磁盘。
    # 函数用途: 清空当前服务缓存并安排下一次重新读取正文与guard。
    def clear_cache(self) -> None:
        from .skill_learning_versions import invalidate_learning_state_cache

        invalidate_learning_state_cache(self.home_paths)
        with self._lock:
            self._reset_locked()
            self._force_manifest_reload = True
            self._learning_state = None
            self._learning_policy = None
            self._learning_selection = None

    # LLM: 调用方持服务锁；换代后在途构建只把结果交给已在等的调用，不再登记进缓存。
    # 函数用途: 清空全部发现、快照与目录状态缓存并换代。
    def _reset_locked(self) -> None:
        self._cache.clear()
        self._manifest_cache = None
        self._roots.clear()
        self._manifests.clear()
        self._root_refs.clear()
        self._contents.clear()
        self._content_refs.clear()
        self._resolved_anchors.clear()
        with _PROCESS_SKILL_CACHE_LOCK:
            self._root_states.clear()
        self._workspace_snapshots.clear()
        self._generation += 1

    def _resolve_anchor_dir(self, raw: str | Path, memo: dict[str, tuple[Path, bool]]) -> tuple[Path, bool]:
        expanded = str(Path(raw).expanduser())
        hit = memo.get(expanded)
        if hit is not None:
            return hit
        use_fast = os.name != "nt" and os.path.realpath is _DEFAULT_REALPATH
        tag = _dir_anchor_tag(expanded) if use_fast else "non_dir"
        is_real_dir = tag not in ("missing", "non_dir")
        if use_fast and is_real_dir:
            with self._lock:
                cached = self._resolved_anchors.get(expanded)
                if cached is not None and cached[0] == tag:
                    self._resolved_anchors.move_to_end(expanded)
                    result = (cached[1], True)
                    memo[expanded] = result
                    return result
        resolved = Path(expanded).resolve(strict=False)
        if use_fast and is_real_dir:
            with self._lock:
                self._resolved_anchors[expanded] = (tag, resolved)
                self._resolved_anchors.move_to_end(expanded)
                capacity = self._capacity
                while len(self._resolved_anchors) > capacity:
                    self._resolved_anchors.popitem(last=False)
        result = (resolved, is_real_dir)
        memo[expanded] = result
        return result

    # 根签名按校验窗口复用；已检测到的目录或资源变化仍须重建，包和策略每次核对。
    # LLM: primary_workspace_root 是宿主让模型写普通 Skill 的主工作区（会话执行目录或工具工作区）；运行任务目录与它不同时，
    #   两处的 .agents/.agent skills 都要进快照，否则工作流 skill_ids 找不到模型按提示写好的 Skill。
    # 函数用途: 创建或复用当前 owner 的逐轮快照，并单独报告能力包发现错误。
    def snapshot_for(
        self,
        workspace_root: str | Path | None = None,
        *,
        force_reload: bool = False,
        validate_roots: bool = False,
        primary_workspace_root: str | Path | None = None,
    ) -> SkillSnapshot:
        turn_entry = primary_workspace_root is not None
        anchor_memo: dict[str, tuple[Path, bool]] = {}
        raw_workspace = workspace_root or self.workspace_root
        workspace, _ = self._resolve_anchor_dir(raw_workspace, anchor_memo)
        if primary_workspace_root and str(primary_workspace_root) not in (str(raw_workspace), str(workspace)):
            resolved_primary, _ = self._resolve_anchor_dir(primary_workspace_root, anchor_memo)
            primary = None if resolved_primary == workspace else resolved_primary
        else:
            primary = None
        policy = self.policy_provider()
        if not policy.skills_enabled:
            # 总闸关闭：空快照（来源名单是细粒度控制，总闸是 effective flag——对称 memory_policy）
            return _build_snapshot((), (), policy, workspace)
        from . import skill_learning_versions
        from .skill_learning_versions import (
            freeze_learned_snapshot,
            invalidate_learning_state_cache,
            learning_catalog_projection,
            learning_recommendation_projection,
            learning_state_fingerprint,
        )
        if force_reload:
            invalidate_learning_state_cache(self.home_paths)
        elif validate_roots:
            skill_learning_versions.forget_learning_step(self.home_paths)
        limit = int(self.learning_recommended_limit_provider())
        explore = max(0, min(100, int(self.learning_explore_percent_provider())))
        default_learning_hooks = (
            skill_learning_versions.learning_state_fingerprint is _DEFAULT_LEARNING_FINGERPRINT
            and skill_learning_versions.learning_recommendation_projection is _DEFAULT_LEARNING_PROJECTION
            and _path_stat_signature is _DEFAULT_PATH_STAT_SIGNATURE
        )
        verified_stats = None
        if (
            not force_reload
            and default_learning_hooks
            and self._learning_state in (None, "")
            and _learning_registry_status(self.home_paths) == "absent"
        ):
            learning_state = ""
            selection_digest = ""
        elif default_learning_hooks:
            learning_state, selection_digest, verified_stats = learning_catalog_projection(
                self.home_paths, recommended_limit=limit, explore_percent=explore,
            )
        else:
            learning_state = learning_state_fingerprint(self.home_paths)
            selection_digest = learning_recommendation_projection(
                self.home_paths,
                recommended_limit=limit,
                explore_percent=explore,
            )
        policy_pair = (limit, explore)
        with self._lock:
            # 托管发布/语义变更只失效当前 owner 私有状态；绝不联动驱逐跨 owner 的共享/builtin 进程缓存。
            # 若仅动态策略(limit/explore)变化且基础学习状态未变，保留目录清单缓存，仅按新配额重冻快照。
            disk_state_changed = (
                self._learning_state is not None
                and (
                    self._learning_state != learning_state
                    or (self._learning_policy == policy_pair and self._learning_selection != selection_digest)
                )
            )
            if disk_state_changed:
                self._reset_locked()
            self._learning_state = learning_state
            self._learning_policy = policy_pair
            self._learning_selection = selection_digest
        roots, known_missing = self._skill_roots_and_missing(
            workspace, policy, primary, anchor_memo=anchor_memo,
        )
        manifest, discovery_errors, signature, content, generation = self._manifest_for(
            roots,
            force_reload=force_reload,
            validate_roots=validate_roots,
            validate_private_roots=turn_entry,
            known_missing=known_missing,
            verified_stats=verified_stats,
        )
        packages, package_errors = self._packages()
        discovery_errors.extend(package_errors)
        learning = f"{learning_state}:{limit}:{explore}:{selection_digest}"
        fingerprint = _snapshot_fingerprint(manifest, discovery_errors, policy, workspace, packages) + learning
        shared_fingerprint = _snapshot_fingerprint(manifest, discovery_errors, policy, Path(), packages) + learning
        content_key = content + shared_fingerprint
        cache_key = (policy.owner_id, signature)
        with self._lock:
            cached = None if force_reload else self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                self._trim_caches_locked()
        if cached is not None and cached[1] == content_key:
            return self._bind_workspace(cached[3], workspace, fingerprint, content_key)

        def build() -> SkillSnapshot:
            with self._lock:
                ready = None if force_reload else self._contents.get(content_key)
            if ready is not None:  # 上一位领头者刚登记完：直接共用
                return ready
            built = _build_snapshot(manifest, discovery_errors, policy, Path(), packages)
            built = freeze_learned_snapshot(
                built,
                self.home_paths,
                recommended_limit=limit,
                explore_percent=explore,
            )
            built = replace(built, fingerprint=shared_fingerprint)
            with self._lock:
                if self._generation == generation:
                    self._contents[content_key] = built
            return built

        with self._lock:
            shared = None if force_reload else self._contents.get(content_key)
        if shared is None:
            shared = build() if force_reload else self._shared(("content", content_key, generation), build)
        snapshot = self._bind_workspace(shared, workspace, fingerprint, content_key)
        with self._lock:
            if self._generation == generation:
                value = (signature, content_key, roots, shared)
                self._contents.setdefault(content_key, shared)
                self._hold_locked(value, 1)
                previous = self._cache.pop(cache_key, None)
                self._cache[cache_key] = value
                if previous is not None:
                    self._hold_locked(previous, -1)
                self._trim_caches_locked()
        return snapshot

    def _bind_workspace(self, snapshot: SkillSnapshot, workspace: Path, fingerprint: str, content_key: str) -> SkillSnapshot:
        with self._lock:
            key = (content_key, str(workspace))
            bound = self._workspace_snapshots.get(key)
            if bound is None:
                bound = replace(snapshot, workspace_root=str(workspace), fingerprint=fingerprint)
                self._workspace_snapshots[key] = bound
            return bound

    # 调用方持服务锁；内容缓存撤销自己的根引用，不会提前释放清单缓存仍持有的根。
    # 函数用途: 登记或撤销一个工作区缓存条目对根结果与内容快照的引用。
    def _hold_locked(self, value: tuple, delta: int) -> None:
        _signature, content, roots, _snapshot = value
        count = self._content_refs.get(content, 0) + delta
        if count > 0:
            self._content_refs[content] = count
        else:
            self._content_refs.pop(content, None)
            self._contents.pop(content, None)
        self._hold_roots_locked(roots, delta)

    def _hold_roots_locked(self, roots: tuple[SkillRoot, ...], delta: int) -> None:
        for root in roots:
            canonical, count = self._root_refs.get(root, (root, 0))
            count += delta
            if count > 0:
                self._root_refs[root] = (canonical, count)
                continue
            self._root_refs.pop(root, None)
            released = self._roots.pop(root, None)
            with _PROCESS_SKILL_CACHE_LOCK:
                self._root_states.pop(str(root.path), None)
                for directory in (released.keyed if released is not None else ()):
                    self._root_states.pop(directory, None)

    def _trim_caches_locked(self) -> None:
        capacity = self._capacity
        while len(self._cache) > capacity:
            self._hold_locked(self._cache.popitem(last=False)[1], -1)
        while len(self._manifests) > capacity:
            released, _ = self._manifests.popitem(last=False)
            self._hold_roots_locked(released, -1)
        while len(self._resolved_anchors) > capacity:
            self._resolved_anchors.popitem(last=False)
        with _PROCESS_SKILL_CACHE_LOCK:
            while len(self._root_states) > capacity:
                self._root_states.popitem(last=False)

    # LLM: 同键并发只构建一次，其余调用等同一结果或原异常；构建在服务锁外，锁只护登记表。领头者被中断时各自重建。
    # 函数用途: 合并同一根发现或同一内容快照的并发构建。
    def _shared(self, key: tuple, build: Callable[[], object]):
        with self._lock:
            future = self._builds.get(key)
            leader = future is None
            if leader:
                future = self._builds[key] = Future()
        if not leader:
            try:
                return future.result()
            except CancelledError:
                return build()
        try:
            result = build()
        except Exception as exc:
            future.set_exception(exc)
            raise
        except BaseException:
            future.cancel()
            raise
        finally:
            with self._lock:
                if self._builds.get(key) is future:
                    self._builds.pop(key)
        future.set_result(result)
        return result

    # 标准根按完整校验时刻限频；显式挂载、guard 钩子和宿主代次保留旧合同，force/clear 必须重扫。
    # 根发现仍合流；私有状态随服务释放，进程仅保留 builtin 树，磁盘 I/O 不占服务锁。
    # 函数用途: 返回当前根集合的manifest、错误、完整签名、只含有内容根的内容签名及所用缓存代次。
    def _manifest_for(
        self,
        roots: tuple[SkillRoot, ...],
        *,
        force_reload: bool,
        validate_roots: bool = False,
        validate_private_roots: bool = False,
        known_missing: frozenset[Path] = frozenset(),
        verified_stats: VerifiedSkillStats | None = None,
    ):
        generations = getattr(self.home_paths, 'immutable_skill_root_generations', {})
        generations = generations if isinstance(generations, dict) else {}
        public_generation = _public_skill_generation
        with self._lock:
            force = force_reload or self._force_manifest_reload
            if force:
                self._force_manifest_reload = False
                self._reset_locked()
            generation = self._generation
            # 只比对不确认：所读代次在下面的复核完成后才记下；复核期间的新递增会让下一次发现再核一遍。
            public_stale = self._public_generation != public_generation
        if force:
            _invalidate_public_skill_cache(roots)
        immediate_roots = set(self._extra_roots)
        custom_guard = evaluate_skill_guard_gate is not _STATIC_SKILL_GUARD
        # 未接能力包版本读口的旧插件宿主，维持逐轮现场发现的原合同。
        legacy_plugin_host = self.plugin_roots is not None and self.package_provider is None
        can_skip_missing = (
            bool(known_missing)
            and not force
            and _root_signature_part is _DEFAULT_ROOT_SIGNATURE_PART
            and _path_stat_signature is _DEFAULT_PATH_STAT_SIGNATURE
        )
        parts: dict[SkillRoot, bytes] = {}
        for root in roots:
            if can_skip_missing and root.path in known_missing and root.source not in {"builtin", "shared"}:
                parts[root] = b""
                continue
            parts[root] = _root_signature_part(
                root,
                generations,
                self._root_states,
                validate=(
                    validate_roots
                    or custom_guard
                    or legacy_plugin_host
                    or root.path in immediate_roots
                    or (public_stale and root.source in {"builtin", "shared"})
                    or (validate_private_roots and root.source in {"workspace", "owner"})
                ),
                **({"verified_stats": verified_stats} if verified_stats and root.source == "owner" else {}),
                **({"owner_home": Path(self.home_paths.owner_home_dir)} if (
                    root.source in {"owner", "workspace"} and not validate_roots and not custom_guard
                    and not legacy_plugin_host and _root_signature_part is _DEFAULT_ROOT_SIGNATURE_PART
                ) else {}),
            )
        signature = hashlib.sha256(b"".join(parts.values())).hexdigest()
        with self._lock:
            self._trim_caches_locked()
            cached = self._manifests.get(roots)
            if cached is not None and cached[0] == signature:
                # 复核已完整结束才确认所读公开代次；单调前移，较早开始的调用不会回退更新的确认。
                self._public_generation = max(self._public_generation, public_generation)
                self._manifests.move_to_end(roots)
                self._manifest_cache = (roots, signature, list(cached[1]), cached[2])
                return list(cached[1]), list(cached[2]), signature, cached[3], generation
            found = {root: self._roots.get(root) for root in roots}
        missing = tuple(root for root in roots if found[root] is None or found[root].part != parts[root])
        if missing:
            # 仍经 _build_manifest 单参数读口发现(一次未命中一次构建)；服务上下文把每个根交给按根合流的发现。
            def discover(root: SkillRoot) -> tuple[list, list]:
                found[root] = self._root_manifest(root, parts[root], generation)
                return list(found[root].items), list(found[root].errors)

            token = _SERVICE_ROOT_DISCOVERY.set(discover)
            try:
                _build_manifest(missing)
            finally:
                _SERVICE_ROOT_DISCOVERY.reset(token)
        results = [found[root] if found[root] is not None and found[root].part == parts[root]
                   else self._root_manifest(root, parts[root], generation) for root in roots]
        manifest = [item for result in results for item in result.items]
        errors = [error for result in results for error in result.errors]
        content = hashlib.sha256(b"".join(result.part for result in results if result.items or result.errors)).hexdigest()
        complete = all(result.complete for result in results)
        with self._lock:
            # 整根本轮不可枚举的结果可重试：不登记、不确认公开代次，下一次调用重扫并自动恢复。
            if complete:
                self._public_generation = max(self._public_generation, public_generation)
            if complete and self._generation == generation:
                self._manifest_cache = (roots, signature, manifest, tuple(errors))
                previous = self._manifests.pop(roots, None)
                self._manifests[roots] = (signature, tuple(manifest), tuple(errors), content)
                if previous is None:
                    self._hold_roots_locked(roots, 1)
                self._trim_caches_locked()
        return manifest, errors, signature, content, generation

    # LLM: 分量一致直接复用；否则同根同分量合流成一次发现，私有根把上一版目录身份交给发现以复用未变目录。
    #   当代的结果才登记；被淘汰目录的私有状态随之丢弃。
    # 函数用途: 取得单个根在当前签名分量下的发现结果。
    def _root_manifest(self, root: SkillRoot, part: bytes, generation: int) -> _RootManifest:
        with self._lock:
            cached = self._roots.get(root)
        if cached is not None and cached.part == part:
            return cached
        previous = cached.keyed if cached is not None else {}

        def discover() -> _RootManifest:
            with self._lock:
                ready = self._roots.get(root)
            if ready is not None and ready.part == part:  # 上一位领头者刚登记完：直接共用
                return ready
            # 同一份公开根对谁都一样：别的用户的服务已按同一签名完整读过，就不为这个用户再把整棵树读一遍。
            shareable = root.source in _PUBLIC_SKILL_SOURCES and evaluate_skill_guard_gate is _STATIC_SKILL_GUARD
            with _PROCESS_SKILL_CACHE_LOCK:
                public_generation = _public_skill_generation
                known = _PROCESS_PUBLIC_MANIFESTS.get(root) if shareable else None
            if known is not None and known.part == part:
                with self._lock:
                    if self._generation == generation:
                        self._roots[root] = known
                        self._roots.move_to_end(root)
                return known
            keyed: dict[str, tuple[tuple[str, str], SkillManifestItem]] = {}
            try:
                items, errors = _discover_root(root, previous=previous, keyed=keyed, tree_cache=self._root_states)
            except _RootScanIncomplete as exc:
                if exc.partial is not None:
                    return _RootManifest(part, exc.partial[0], exc.partial[1], previous, complete=False)
                last = ready if ready is not None else cached
                return _RootManifest(part, last.items if last is not None else (), (exc.error,), previous, complete=False)
            result = _RootManifest(part, tuple(items), tuple(errors), keyed)
            if shareable and not errors:
                with _PROCESS_SKILL_CACHE_LOCK:
                    # 带错误的清单（可能只是一次读失败）不给别人用；读的过程中管理员刷新过的也不登记。
                    if public_generation == _public_skill_generation:
                        _PROCESS_PUBLIC_MANIFESTS.pop(root, None)
                        _PROCESS_PUBLIC_MANIFESTS[root] = result
                        while len(_PROCESS_PUBLIC_MANIFESTS) > _PROCESS_ROOT_CACHE_MAX_ENTRIES:
                            _PROCESS_PUBLIC_MANIFESTS.pop(next(iter(_PROCESS_PUBLIC_MANIFESTS)))
            with self._lock:
                if self._generation == generation:
                    self._roots[root] = result
                    self._roots.move_to_end(root)
                    with _PROCESS_SKILL_CACHE_LOCK:
                        for directory in previous.keys() - keyed.keys():
                            self._root_states.pop(directory, None)
            return result

        return self._shared(("root", root, part, generation), discover)

    # LLM: provider 错误只清空内容包集合并进入 errors；普通 Skill 与旧插件 Skill 不因包账损坏而消失。
    # 函数用途: 校验并冻结包提供者返回的元数据，防止重复包 ID 和可变伪快照混进本轮。
    def _packages(self) -> tuple[tuple[CapabilityPackageSnapshot, ...], list[SkillLoadError]]:
        if self.package_provider is None:
            return (), []
        try:
            packages = tuple(self.package_provider())
            if (any(not isinstance(package, CapabilityPackageSnapshot) for package in packages)
                    or len({package.package_id for package in packages}) != len(packages)):
                raise ValueError("能力包快照类型或身份无效")
            return tuple(sorted(packages, key=lambda package: package.package_id)), []
        except (OSError, ValueError, TypeError) as exc:
            return (), [SkillLoadError("", "CAPABILITY_PACKAGE_DISCOVERY_FAILED", type(exc).__name__, "capability_package")]

    # LLM: 本地根和资产共用声明，共享/内置路径来自可信home_paths，extra不能覆盖标准根。
    #   主工作区根只补同一 workspace 来源的 .agents/.agent skills 两个目录，排在标准根之后，同名时运行任务目录优先。
    # 函数用途: 返回当前工作区、默认工作区、Owner、共享、内置与主工作区的去重根。
    def base_roots(self, workspace_root: Path, primary_workspace_root: Path | None = None) -> tuple[SkillRoot, ...]:
        return _dedupe_roots(self._base_root_candidates(workspace_root, primary_workspace_root))

    def _base_root_candidates(self, workspace_root: Path, primary_workspace_root: Path | None) -> list[SkillRoot]:
        primary = () if primary_workspace_root is None else (
            (Path(primary_workspace_root) / ".agents/skills", "workspace"),
            (Path(primary_workspace_root) / ".agent/skills", "workspace"))
        extras = ((Path(self.home_paths.shared_skills_dir), "shared"),
                  (Path(self.home_paths.shared_builtin_dir), "builtin"),
                  *primary,
                  *((path, "workspace") for path in self._extra_roots))
        return [SkillRoot(path, source) for path, source in skill_catalog_roots(
            self.home_paths.owner_home_dir, workspace_root, extras)]

    # LLM: 原来源过滤与优先级不变；只复用规范根声明，插件根仍最后且只在真实发现入口调用。
    # 函数用途: 给普通方法发现生成原授权根集合，不增加扫描或来源授权。
    def _skill_roots(
        self,
        workspace_root: Path,
        policy: EffectiveOwnerPolicy,
        primary_workspace_root: Path | None = None,
    ) -> tuple[SkillRoot, ...]:
        return self._skill_roots_and_missing(workspace_root, policy, primary_workspace_root)[0]

    def _skill_roots_and_missing(
        self,
        workspace_root: Path,
        policy: EffectiveOwnerPolicy,
        primary_workspace_root: Path | None = None,
        *,
        anchor_memo: dict[str, tuple[Path, bool]] | None = None,
    ) -> tuple[tuple[SkillRoot, ...], frozenset[Path]]:
        enabled = set(policy.enabled_skill_sources)
        if os.name == "nt" or os.path.realpath is not _DEFAULT_REALPATH:
            roots = [root for root in self._base_root_candidates(workspace_root, primary_workspace_root)
                     if not enabled or root.source in enabled]
            if self.plugin_roots is not None:
                roots.extend(SkillRoot(Path(path), source) for path, source in self.plugin_roots())
            resolved = _dedupe_roots(roots)
            missing: set[Path] = set()
        else:
            memo = anchor_memo if anchor_memo is not None else {}
            stat_memo: dict[Path, str] = {}
            ws_resolved, _ = self._resolve_anchor_dir(workspace_root, memo)
            home_resolved, _ = self._resolve_anchor_dir(self.home_paths.owner_home_dir, memo)
            candidates: list[tuple[Path, str, bool, bool]] = []
            if not enabled or "workspace" in enabled:
                for base, rel in (
                    (ws_resolved, (".agents", "skills")),
                    (ws_resolved, (".agent", "skills")),
                    (home_resolved, ("workspace", ".agents", "skills")),
                    (home_resolved, ("workspace", ".agent", "skills")),
                ):
                    path, is_enoent = _resolve_subpath_beneath(base, rel, stat_memo)
                    candidates.append((path, "workspace", False, is_enoent))
            if not enabled or "owner" in enabled:
                for rel in (("skills",), ("skills", "learned"), ("learned",)):
                    path, is_enoent = _resolve_subpath_beneath(home_resolved, rel, stat_memo)
                    candidates.append((path, "owner", False, is_enoent))
            if not enabled or "shared" in enabled:
                raw_shared = Path(self.home_paths.shared_skills_dir)
                shared_resolved, shared_is_dir = self._resolve_anchor_dir(raw_shared, memo)
                linked = (not shared_is_dir) and os.path.islink(raw_shared)
                candidates.append((
                    Path(os.path.abspath(raw_shared)) if linked else shared_resolved,
                    "shared",
                    linked,
                    False,
                ))
            if not enabled or "builtin" in enabled:
                raw_builtin = Path(self.home_paths.shared_builtin_dir)
                builtin_resolved, builtin_is_dir = self._resolve_anchor_dir(raw_builtin, memo)
                linked = (not builtin_is_dir) and os.path.islink(raw_builtin)
                candidates.append((
                    Path(os.path.abspath(raw_builtin)) if linked else builtin_resolved,
                    "builtin",
                    linked,
                    False,
                ))
            if primary_workspace_root is not None and (not enabled or "workspace" in enabled):
                prim_resolved, _ = self._resolve_anchor_dir(primary_workspace_root, memo)
                if prim_resolved != ws_resolved:
                    for rel in ((".agents", "skills"), (".agent", "skills")):
                        path, is_enoent = _resolve_subpath_beneath(prim_resolved, rel, stat_memo)
                        candidates.append((path, "workspace", False, is_enoent))
            if self._extra_roots and (not enabled or "workspace" in enabled):
                for extra in self._extra_roots:
                    extra_resolved, _ = self._resolve_anchor_dir(extra, memo)
                    candidates.append((extra_resolved, "workspace", False, False))
            if self.plugin_roots is not None:
                for path, source in self.plugin_roots():
                    plug_resolved, _ = self._resolve_anchor_dir(Path(path), memo)
                    candidates.append((plug_resolved, source, False, False))
            deduped: list[SkillRoot] = []
            seen: set[tuple[str, str]] = set()
            missing = set()
            for actual_path, source, linked, is_enoent in candidates:
                dedupe_target = str(actual_path.resolve(strict=False)) if linked else str(actual_path)
                key = (source, dedupe_target)
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(SkillRoot(actual_path, source))
                if is_enoent and not linked:
                    missing.add(actual_path)
            resolved = tuple(deduped)
        # 先完成本次来源过滤和链接解析。只借用本服务仍持有的同来源同路径根，
        # 不合并 Windows 上仅大小写不同的路径，也不保留额外的历史根。
        with self._lock:
            held_roots = tuple(
                held[0] if (held := self._root_refs.get(root)) and str(held[0].path) == str(root.path) else root
                for root in resolved
            )
        return held_roots, frozenset(missing)


# 来源和真实存在的路径参与身份；缺失根为空分量，不能让工作区名称挤占内容缓存。
# 函数用途: 计算单个根在根集合签名里的分量，供整组签名与按根复用共用。
def _root_signature_part(root: SkillRoot, generations: dict, tree_cache: dict | None, *, validate: bool = False,
                         verified_stats: VerifiedSkillStats | None = None,
                         owner_home: Path | None = None) -> bytes:
    head = repr((str(root.path), root.source)).encode()
    generation = generations.get(str(root.path)) if root.source in {'builtin', 'shared'} else None
    if isinstance(generation, str) and generation:
        # 根替换/删除仍实时失效；内容不可变性是宿主安装发布合同，不适用于workspace/owner/plugin。
        return head + repr(('immutable-release', generation, _path_stat_signature(root.path))).encode()
    private = tree_cache if root.source != "builtin" else None
    path_limit = _PROCESS_ROOT_CACHE_MAX_PATHS if root.source in _PUBLIC_SKILL_SOURCES else None
    state = _skill_tree_state(root.path, builtin=root.source == "builtin", cache=private, validate=validate,
                              path_limit=path_limit, verified_stats=verified_stats, owner_home=owner_home)
    return head + state.digest.encode() if state.digest else b""


# LLM: 文件/链接两种身份、权限及纳秒时间参与指纹；读不到时保留errno，中断不吞掉。
#   POSIX先lstat：非链接时stat与lstat描述同一inode，直接复用省一次系统调用；链接才再跟随取目标。
#   Windows的目录联接lstat不报链接，仍保持先stat后lstat的原顺序。
# 函数用途: 获取不读正文的文件状态，区分不存在、不可读和符号链接目标变化。
def _path_stat_signature(path: Path) -> tuple:
    try:
        if os.name == "nt":
            target = path.stat()
            link = path.lstat()
        else:
            link = path.lstat()
            target = path.stat() if stat.S_ISLNK(link.st_mode) else link
        return (str(path), target.st_mtime_ns, target.st_size, target.st_ctime_ns,
                target.st_dev, target.st_ino, target.st_mode,
                link.st_ino, link.st_ctime_ns, link.st_mode)
    except InterruptedError:
        raise
    except OSError as exc:
        return str(path), type(exc).__name__, exc.errno


# 完整根校验限频，根本身的增删和身份变化仍立即失效；发现正文时 validate=True 保留原前后复核。
# 非 builtin 只写服务自己的有界表，直接调用不把私有树登记进进程缓存。
# 在 Skill 目录之外均按发现同一深度与隐藏目录边界遍历；公开根传 path_limit 与受管遍历对齐，私有根不做路径截断；Skill 目录内均完整列名。
def _skill_tree_state(
    path: Path, *, builtin: bool = False, cache: dict | None = None, validate: bool = False, path_limit: int | None = None,
    verified_stats: VerifiedSkillStats | None = None, owner_home: Path | None = None,
) -> _SkillTreeState:
    first = _path_stat_signature(path)
    now = time.monotonic()
    key = first if len(first) >= 7 else None
    if key is None:
        digest = "" if first[2] == errno.ENOENT else hashlib.sha256(repr((first,)).encode()).hexdigest()
        return _SkillTreeState((first,), digest, validated_at=now)
    with _PROCESS_SKILL_CACHE_LOCK:
        if cache is not None:
            slot = cache.get(str(path)) if key is not None else None
            cached = slot[1] if slot is not None and slot[0] == key else None
            if cached is not None and isinstance(cache, OrderedDict):
                cache.move_to_end(str(path))
        else:
            cached = _PROCESS_BUILTIN_ROOT_CACHE.get(key) if builtin and key is not None else None
    revision = None
    if owner_home is not None and stat.S_ISDIR(first[-1]):
        from .skill_learning_versions import managed_tree_revision

        revision = managed_tree_revision(owner_home, path, register=cached is None)
        if cached is not None and cached.settled and revision is not None and revision == cached.revision:
            return cached
    if cached is not None and revision is None and not validate and (builtin or 0 <= now - cached.validated_at < CACHE_TRUST_AGE_SECONDS):
        return cached
    # 子根的代次不能与父根通用。没有递归凭据时只在本步共用，永不据此签发跨步凭据。
    signatures = None
    if (verified_stats is not None and verified_stats.revision == revision
            and (revision is None or verified_stats.root == path)):
        signatures = verified_stats.signatures
    if (cached is not None and (builtin or cached.settled)
            and all((signatures[row[0]] if signatures and row[0] in signatures
                     else _path_stat_signature(Path(row[0]))) == row for row in cached.stats[1:])):
        state = replace(cached, validated_at=now, revision=None)
    else:
        scanned = None
        for attempt in range(5):
            scanned = _scan_skill_tree_stats(path, path_limit=path_limit)
            if scanned is not None:
                break
            _sleep = getattr(time, "sleep", None)
            if callable(_sleep):
                _sleep(0.005 * (attempt + 1))
        else:
            import logging
            logging.getLogger(__name__).debug("skill directory changed during stat scan; using best-effort snapshot: %s", path)
            scanned = _scan_skill_tree_stats(path, best_effort=True, path_limit=path_limit)
            if scanned is None:
                scanned = ((first,), False)
        stats, settled = scanned
        digest = "" if len(stats[0]) < 7 and stats[0][2] == errno.ENOENT else hashlib.sha256(repr(stats).encode()).hexdigest()
        state = _SkillTreeState(stats, digest, settled, now)
        key = stats[0] if stats and len(stats[0]) >= 7 else None
    if (revision is not None and state.settled
            and all(len(row) >= 7 and not stat.S_ISLNK(row[-1]) for row in state.stats)
            and revision == managed_tree_revision(owner_home, path, register=False)):
        state = replace(state, revision=revision)
    # owner 根与它的子根重叠。仅借用本步已逐项核过且离开粗时间片的真实目录。
    if signatures is not None and revision is None and state.settled:
        for row in state.stats[1:]:
            if (len(row) >= 7 and stat.S_ISDIR(row[-1])
                    and cache_entry_trustworthy(row[1] + step_looks.looked_ago_ns())):
                signatures[row[0]] = row
    with _PROCESS_SKILL_CACHE_LOCK:
        if cache is not None and key is not None:
            cache[str(path)] = (key, state)
            capacity_fn = getattr(cache, "capacity_provider", None)
            if callable(capacity_fn):
                capacity = capacity_fn()
            else:
                capacity = cache_capacity.owner_agents(_SERVICE_CACHE_MAX_ENTRIES) if cache_capacity is not None else _SERVICE_CACHE_MAX_ENTRIES
            while len(cache) > capacity:
                cache.pop(next(iter(cache)))
        elif builtin and key is not None and len(state.stats) <= _PROCESS_ROOT_CACHE_MAX_PATHS:
            for old in tuple(_PROCESS_BUILTIN_ROOT_CACHE):
                if old[0] == str(path) and old != key:
                    _PROCESS_BUILTIN_ROOT_CACHE.pop(old)
            _PROCESS_BUILTIN_ROOT_CACHE[key] = state
            while (len(_PROCESS_BUILTIN_ROOT_CACHE) > _PROCESS_ROOT_CACHE_MAX_ENTRIES
                   or sum(len(item.stats) for item in _PROCESS_BUILTIN_ROOT_CACHE.values()) > _PROCESS_ROOT_CACHE_MAX_PATHS):
                _PROCESS_BUILTIN_ROOT_CACHE.pop(next(iter(_PROCESS_BUILTIN_ROOT_CACHE)))
    return state


# LLM: 每个目录在列名首末核同一stat；之后再变会使缓存下一次复核失效，不跟随目录符号链接。
#   第二项在列名之前逐目录冻结：全部目录mtime已离开2秒窗口才为True，不能在使用时再判。
#   公开根发现路径额度（discovery_seen）只计入与 builtin_seed._scan_tree 同一遍历边界内的目录项
#   （不计根自身、不计隐藏目录及超过 _MAX_SCAN_DEPTH 目录下的完整资源展开），避免 skill 内隐藏或深层资源
#   挤占后续合法 skill 的发现额度；含 SKILL.md 的目录及其全部后代(guard 扫描的全部资源，含隐藏与更深文件)
#   仍完整列名，资源变化照常使签名失效。
# 函数用途: 获取不会把新增文件永久遗漏的确定性全目录元数据，变化时返回None供有界重扫。
def _scan_skill_tree_stats(
    root: Path, *, best_effort: bool = False, path_limit: int | None = None,
) -> tuple[tuple[tuple, ...], bool] | None:
    pending, signatures, settled, discovery_seen = [(root, 0, False, True)], [], True, 0
    while pending:
        path, depth, complete, in_discovery = pending.pop()
        before = _path_stat_signature(path)
        signatures.append(before)
        if len(before) < 7 or not stat.S_ISDIR(before[6]) or stat.S_ISLNK(before[-1]):
            continue
        if not complete and (depth > _MAX_SCAN_DEPTH or (depth and path.name.startswith("."))):
            continue
        settled = settled and cache_entry_trustworthy(before[1])
        remaining = (
            None if (complete or not in_discovery or path_limit is None) else max(path_limit - discovery_seen, 0)
        )
        limit = None if remaining is None else (remaining + 1 if remaining else 0)
        try:
            listed = tuple(sorted(islice(
                (p for p in path.iterdir() if not (p.name.endswith(".tmp") or p.name.startswith(".tmp"))), limit)))
        except FileNotFoundError:
            continue
        except OSError:
            if best_effort:
                continue
            return None
        if not best_effort and _path_stat_signature(path) != before:
            return None
        children = listed[:remaining] if remaining is not None else listed
        if in_discovery:
            discovery_seen += len(children)
        complete = complete or any(child.name == "SKILL.md" for child in children)
        child_discovery = in_discovery and depth < _MAX_SCAN_DEPTH
        pending.extend(
            (child, depth + 1, complete, child_discovery and not child.name.startswith("."))
            for child in reversed(children)
        )
    return tuple(signatures), settled


# LLM: 清理的只是可重建公开投影，不影响其它Owner私有根或现有快照；下一次guard必须重核。
# 函数用途: 显式刷新时逐出当前公开根的进程目录缓存。
def _invalidate_public_skill_cache(roots: tuple[SkillRoot, ...]) -> None:
    public = {(str(root.path), root.source) for root in roots if root.source in {"builtin", "shared"}}
    with _PROCESS_SKILL_CACHE_LOCK:
        builtin = tuple(root.path for root in roots if root.source == "builtin")
        for key in tuple(_PROCESS_BUILTIN_ROOT_CACHE):
            if any(Path(key[0]).is_relative_to(root) for root in builtin):
                _PROCESS_BUILTIN_ROOT_CACHE.pop(key)
        for key, item in tuple(_PROCESS_SKILL_DIR_CACHE.items()):
            if (str(item.root.path), item.root.source) in public:
                _PROCESS_SKILL_DIR_CACHE.pop(key)
        for root in roots:
            _PROCESS_PUBLIC_MANIFESTS.pop(root, None)


# LLM: 只合并各根发现结果，保持单参数读口，不改变来源优先级或owner边界；服务内调用时逐根交给服务的合流发现。
# 函数用途: 为当前根集合构建manifest与隔离的错误列表。
def _build_manifest(roots: tuple[SkillRoot, ...]) -> tuple[list[SkillManifestItem], list[SkillLoadError]]:
    items: list[SkillManifestItem] = []
    errors: list[SkillLoadError] = []
    discover = _SERVICE_ROOT_DISCOVERY.get() or _discover_root
    for root in roots:
        try:
            discovered, root_errors = discover(root)
        except _RootScanIncomplete as exc:
            discovered, root_errors = (list(exc.partial[0]), list(exc.partial[1])) if exc.partial is not None else (
                [], [exc.error])
        items.extend(discovered)
        errors.extend(root_errors)
    return items, errors


# LLM: 公开受管根(builtin/shared)与管理员刷新共用 builtin_seed._scan_tree 同一有界 lstat 遍历：边走边限深度、
#   隐藏目录、路径数与条数，链接一律记 SKILL_PATH_ESCAPE；根本身无法枚举抛 _RootScanIncomplete(带 SKILL_READ_FAILED)，
#   由服务按可重试结果处理，不静默为空、也不按健康签名缓存。根以下目录/条目枚举失败(遍历记 SKILL_READ_FAILED)时
#   照常读完其余条目，再以 partial 抛出同一异常：结果可用但不缓存。单个 SKILL.md 正文/解析错误仍逐条隔离、可缓存。
#   公开根不经 Path.is_dir() 预判（它把 EIO/EACCES 等吞成 False，会把暂时不可读的根当缺失并按健康签名缓存空清单），
#   缺失/非目录由 _scan_tree 的 lstat 判定；私有根保留原 is_dir 预判。
#   私有根仍按原 rglob 规则（owner不提前递归learned；原可见性、数量、路径拒绝保留）。
#   keyed 给出时(服务内发现)私有目录按目录身份复用 previous 中未变的已备条目，并把本次的身份/条目登记进 keyed。
# 函数用途: 单根发现确定性manifest，公开结果可进程共享，私有根仍独立读取。
def _discover_root(
    root: SkillRoot, *, previous: dict | None = None, keyed: dict | None = None, tree_cache: dict | None = None,
) -> tuple[list[SkillManifestItem], list[SkillLoadError]]:
    errors: list[SkillLoadError] = []
    unreadable: SkillLoadError | None = None
    if root.source in _PUBLIC_SKILL_SOURCES:
        from .builtin_seed import _scan_tree

        notes: list[dict] = []
        try:
            directories = _scan_tree(root.path, root.source, notes)[0]
        except InterruptedError:
            raise
        except OSError as exc:
            raise _RootScanIncomplete(_error(root, root.path, "SKILL_READ_FAILED", f"{type(exc).__name__}: {exc}")) from exc
        errors.extend(_error(root, Path(note["path"]), note["code"], note["message"]) for note in notes)
        unreadable = next((error for error in errors if error.code == "SKILL_READ_FAILED"), None)
        files = sorted(directory / "SKILL.md" for directory in directories)
    else:
        if not root.path.is_dir():
            return [], []
        files = [path for path in sorted(root.path.rglob("SKILL.md")) if _visible_skill_path(root.path, path)
                 and not (root.source == "owner" and root.path.name == "skills"
                          and path.relative_to(root.path).parts[0] == "learned")]
        if len(files) > _MAX_SKILLS_PER_ROOT_COUNT:
            errors.append(_error(root, root.path, "SKILL_ROOT_LIMIT", f"skill count exceeds {_MAX_SKILLS_PER_ROOT_COUNT}"))
            files = files[:_MAX_SKILLS_PER_ROOT_COUNT]
    resolved_root = root.path.resolve(strict=False)
    items: list[SkillManifestItem] = []
    for path in files:
        item, error = _manifest_item(root, resolved_root, path, previous=previous, keyed=keyed, tree_cache=tree_cache)
        if item is not None:
            items.append(item)
        if error is not None:
            errors.append(error)
    if unreadable is not None:
        raise _RootScanIncomplete(unreadable, partial=(tuple(items), tuple(errors)))
    return items, errors


# LLM: 先核路径围栏；仅builtin/shared按全资源stat及来源/分类缓存不可变结果，发布前再核目录避免错键。
#   读正文/guard/冻结都在进程锁外，锁只护表；并发未命中时先登记者胜出，各Owner拿到同一对象。
#   私有目录：服务内发现(keyed给出)按目录身份复用上一版已备条目，只有身份变化的目录重读；目录身份只在
#   列名时已settled才登记供下次复用。直接调用(keyed为空)保持每次独立冻结正文。均不缓存Owner策略。
# 函数用途: 为公开目录共享同一manifest，私有目录按目录身份在服务内复用，不缓存Owner策略。
def _manifest_item(
    root: SkillRoot,
    resolved_root: Path,
    path: Path,
    *, previous: dict | None = None, keyed: dict | None = None, tree_cache: dict | None = None,
) -> tuple[SkillManifestItem | None, SkillLoadError | None]:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        return None, _error(root, path, "SKILL_PATH_ESCAPE", str(exc))
    if root.source not in {"builtin", "shared"}:
        if keyed is None:
            return _read_manifest_item(root, resolved)
        key, settled = _skill_directory_identity(root, resolved, tree_cache=tree_cache)
        reused = (previous or {}).get(key[0])
        if reused is not None and reused[0] == key:
            keyed[key[0]] = reused
            return reused[1], None
        item, error = _read_manifest_item(root, resolved)
        if item is None:
            return None, error
        item = _prepared_item(item)
        if settled and _skill_directory_identity(root, resolved, tree_cache=tree_cache)[0] == key:
            keyed[key[0]] = (key, item)
        return item, None
    key = _skill_directory_key(root, resolved)
    with _PROCESS_SKILL_CACHE_LOCK:
        cached = _PROCESS_SKILL_DIR_CACHE.get(key)
    if cached is not None:
        return cached, None
    item, error = _read_manifest_item(root, resolved)
    if item is None:
        return None, error
    item = _prepared_item(item)
    if key != _skill_directory_key(root, resolved):
        return None, _error(root, path, "SKILL_SOURCE_CHANGED", "skill directory changed during discovery")
    with _PROCESS_SKILL_CACHE_LOCK:
        cached = _PROCESS_SKILL_DIR_CACHE.get(key)
        if cached is not None:
            return cached, None
        # 同目录旧版本不再驻留；不同来源/分类已参与签名，不能错用guard信任级别。
        for old in tuple(_PROCESS_SKILL_DIR_CACHE):
            if old[0] == key[0]:
                _PROCESS_SKILL_DIR_CACHE.pop(old)
        _PROCESS_SKILL_DIR_CACHE[key] = item
        while (len(_PROCESS_SKILL_DIR_CACHE) > _PROCESS_SKILL_CACHE_MAX_ENTRIES
               or sum(len(value.text.encode("utf-8")) for value in _PROCESS_SKILL_DIR_CACHE.values()) > _PROCESS_SKILL_CACHE_MAX_BYTES):
            _PROCESS_SKILL_DIR_CACHE.pop(next(iter(_PROCESS_SKILL_DIR_CACHE)))
        return item, None


# LLM: 解析、guard与资产绑定冻结都只用同一份已冻结正文，对同一目录版本只做一次；结果与Owner策略无关。
# 函数用途: 为发现得到的条目附上解析结果、guard错误与按磁盘开关冻结的快照条目。
def _prepared_item(item: SkillManifestItem) -> SkillManifestItem:
    entry, error = _parse_manifest_entry(item)
    if entry is None:
        return replace(item, parsed_entry=None, load_error=error)
    frozen, freeze_error = freeze_snapshot_entry(entry)
    return replace(item, parsed_entry=entry, load_error=error, frozen_entry=frozen, freeze_error=freeze_error)


# LLM: guard来源、分类、实际正文路径与全部后代stat一起绑定，防同目录两个合法SKILL别名错误共用卡片。
# 函数用途: 生成完整Skill目录的缓存身份，不读取正文或执行脚本。
def _skill_directory_key(root: SkillRoot, path: Path) -> tuple[str, str]:
    return _skill_directory_identity(root, path)[0]


# LLM: 与 _skill_directory_key 同一身份；私有目录状态进调用方自有表，并报告列名时目录是否已settled。
# 函数用途: 返回Skill目录缓存身份及其目录状态是否可信。
def _skill_directory_identity(root: SkillRoot, path: Path, *, tree_cache: dict | None = None) -> tuple[tuple[str, str], bool]:
    private = tree_cache if root.source != "builtin" else None
    state = _skill_tree_state(path.parent, builtin=root.source == "builtin", cache=private, validate=True)
    context = root.source, str(root.path), str(path), _derived_category(root.path, path), state.digest
    return (str(path.parent), hashlib.sha256(repr(context).encode()).hexdigest()), state.settled or root.source == "builtin"


# LLM: 正文只读一次；hash和解析后续使用同一字符串，侧开关在此固定，不写盘。公开受管根经
#   _read_managed_skill_text 与管理员索引同一已核验句柄读取，链接/非普通文件记 SKILL_PATH_ESCAPE。
# 函数用途: 有界读取一个Skill的正文、hash与磁盘启停状态。
def _read_manifest_item(root: SkillRoot, resolved: Path):
    try:
        text = (_read_managed_skill_text(root.path, resolved) if root.source in _PUBLIC_SKILL_SOURCES
                else read_skill_text(resolved))
        enabled = skill_enabled(resolved, split_skill_frontmatter(text)[0])
    except InterruptedError:
        raise
    except NoFollowPathError as exc:
        return None, _error(root, resolved, "SKILL_PATH_ESCAPE", str(exc))
    except (OSError, ValueError) as exc:
        return None, _error(root, resolved, "SKILL_READ_FAILED", str(exc))
    return SkillManifestItem(root, resolved, text, skill_content_sha256(text), enabled), None


# LLM: 从未解析的受管根逐段 no-follow 打开目录与 SKILL.md（拒链接、非普通文件与多硬链接，打开后 fstat 核同一 inode），
#   读到的正是核过的文件；管理员索引与运行时公开根发现共用此读口。超限仍为 ValueError，与 read_skill_text 一致。
# 函数用途: 经同一已核验的普通文件句柄有界读取受管技能根内一个 SKILL.md 正文。
def _read_managed_skill_text(root: Path, path: Path) -> str:
    raw = read_bytes_beneath(root, path.relative_to(root).parts, max_bytes=MAX_SKILL_BYTES)
    if raw is None:
        raise FileNotFoundError(errno.ENOENT, "skill file not found", str(path))
    return raw.decode("utf-8")


# LLM: 全局按名称优先级去重仅处理 Skill manifest；包集合独立按包 ID 固定，不参与该循环。
# 函数用途: 将已扫描 Skill 与包摘要装到同一个不可变快照中。
def _build_snapshot(
    manifest: list[SkillManifestItem],
    discovery_errors: list[SkillLoadError],
    policy: EffectiveOwnerPolicy,
    workspace_root: Path,
    packages: tuple[CapabilityPackageSnapshot, ...] = (),
) -> SkillSnapshot:
    entries: dict[str, SkillSnapshotEntry] = {}
    freeze_errors: dict[str, SkillLoadError] = {}
    errors = list(discovery_errors)
    for item in manifest:
        entry, error, freeze_error = _assembled_entry(item, policy)
        if error is not None:
            errors.append(error)
            continue
        if entry is not None and entry.name not in entries:
            entries[entry.name] = entry
            if freeze_error is not None:
                freeze_errors[entry.name] = freeze_error
    ordered = tuple(sorted(entries.values(), key=lambda entry: (entry.source, entry.name)))
    # 已在发现时冻结失败的条目沿原顺序(排序后的条目序)把错误接在发现/解析错误之后，与快照构造时冻结一致。
    errors.extend(freeze_errors[entry.name] for entry in ordered if entry.name in freeze_errors)
    fingerprint = _snapshot_fingerprint(manifest, discovery_errors, policy, workspace_root, packages)
    return SkillSnapshot(
        entries=ordered,
        errors=tuple(errors),
        fingerprint=fingerprint,
        owner_id=policy.owner_id,
        workspace_root=str(workspace_root),
        packages=packages,
    )


# LLM: 进程只共享冻结公开投影；disabled/共享allowlist每Owner重新计算，不能缓存最终enabled。
# 函数用途: 将公开或私有发现事实按当前Owner策略装入快照。
def _entry_from_manifest(
    item: SkillManifestItem,
    policy: EffectiveOwnerPolicy,
) -> tuple[SkillSnapshotEntry | None, SkillLoadError | None]:
    entry, error = item.parsed_entry, item.load_error
    if entry is None and error is None:
        entry, error = _parse_manifest_entry(item)
    if error is not None:
        return None, error
    enabled = entry.enabled and entry.name not in set(policy.disabled_skills)
    if item.root.source == "shared" and policy.enabled_shared_skills:
        enabled = enabled and entry.name in set(policy.enabled_shared_skills)
    return replace(entry, enabled=enabled), None


# LLM: 与 _entry_from_manifest 同一启停判定；Owner仍启用且发现时已冻结时直接共用冻结条目(含冻结失败的禁用条目与错误)，
#   被Owner策略禁用的条目不带绑定、不报冻结错误，与快照构造时只冻结启用条目一致。
# 函数用途: 为快照组装取得策略后的条目、跳过原因与发现时的冻结错误。
def _assembled_entry(
    item: SkillManifestItem, policy: EffectiveOwnerPolicy,
) -> tuple[SkillSnapshotEntry | None, SkillLoadError | None, SkillLoadError | None]:
    entry, error = _entry_from_manifest(item, policy)
    if error is not None or entry is None:
        return None, error, None
    if entry.enabled and item.frozen_entry is not None:
        return item.frozen_entry, None, item.freeze_error
    return entry, None, None


# LLM: parser使用manifest.text而非磁盘二读；guard仍核整个目录，缓存的是冻结条目/错误而非可变SkillCard。
# 函数用途: 把同一份正文解析、验证并生成与Owner策略无关的Skill投影。
def _parse_manifest_entry(item: SkillManifestItem):
    try:
        card = _card_from_manifest_text(item)
        _validate_card(card)
    except (OSError, TypeError, ValueError) as exc:
        return None, _error(item.root, item.path, "SKILL_PARSE_FAILED", str(exc))
    decision = evaluate_skill_guard_gate(
        item.path.parent,
        SkillGuardRequest(source=item.root.source, skill_name=card.name),
    )
    if not decision.allowed:
        return None, _error(item.root, item.path, "SKILL_GUARD_DENIED", _guard_codes(decision.to_dict()))
    return _snapshot_entry(item, card, card.category, item.enabled and card.enabled), None


# LLM: 复用原有有界frontmatter/list codec及必填规则；只从已冻结文本建卡，磁盘enabled不二读。
# 函数用途: 在不改变文件parser公共签名的情况下消除manifest卡片与hash的双读竞态。
def _card_from_manifest_text(item: SkillManifestItem) -> SkillCard:
    meta, _ = split_skill_frontmatter(item.text)
    if not _has_frontmatter(item.text):
        raise ValueError("missing YAML frontmatter delimited by ---")
    if not str(meta.get("description") or "").strip():
        raise ValueError("missing frontmatter field: description")
    category = meta.get("category")
    return SkillCard(
        name=str(meta.get("name") or item.path.parent.name).strip(),
        description=str(meta["description"]).strip(), path=item.path,
        when_to_use=str(meta.get("when_to_use", "")).strip(),
        category=(str(category).strip() if category is not None else "") or _derived_category(item.root.path, item.path),
        platforms=_as_list(meta.get("platforms")), scope=str(meta.get("scope", "workspace")).strip() or "workspace",
        tags=_as_list(meta.get("tags")), capabilities=_as_list(meta.get("capabilities")),
        tools_required=_as_list(meta.get("tools_required")),
        risk_level=str(meta.get("risk_level", "low")).strip() or "low", source=item.root.source, enabled=item.enabled,
    )


# LLM: 正文 hash 来自同次 manifest，enabled 沿用上游决策；这里只投影卡片，不重新读盘或计算 Owner 授权。
# 函数用途: 把技能卡片及发现事实转换为字段冻结的 Skill 快照条目。
def _snapshot_entry(
    item: SkillManifestItem,
    card: SkillCard,
    category: str,
    enabled: bool,
) -> SkillSnapshotEntry:
    source = item.root.source
    return SkillSnapshotEntry(
        stable_id=f"{source}:{card.name}",
        name=card.name,
        description=card.description,
        path=str(item.path),
        source=source,
        category=category or "general",
        content_sha256=item.content_sha256,
        enabled=enabled,
        when_to_use=card.when_to_use,
        platforms=tuple(card.platforms),
        tags=tuple(card.tags),
        capabilities=tuple(card.capabilities),
        tools_required=tuple(card.tools_required),
        risk_level=card.risk_level,
    )


# LLM: 全启用无包时保原指纹；明确禁用加入指纹防侧文件改动复用旧授权，包摘要/代次仍完整，不编码读取回调。
# 函数用途: 为缓存与在途决策比较生成 owner、策略、公开方法及能力包版本摘要。
def _snapshot_fingerprint(
    manifest: list[SkillManifestItem],
    errors: list[SkillLoadError],
    policy: EffectiveOwnerPolicy,
    workspace_root: Path,
    packages: tuple[CapabilityPackageSnapshot, ...] = (),
) -> str:
    digest = hashlib.sha256()
    digest.update(str(workspace_root).encode("utf-8"))
    digest.update(
        repr(
            (
                policy.owner_id,
                policy.enabled_skill_sources,
                policy.disabled_skills,
                policy.enabled_shared_skills,
            )
        ).encode()
    )
    for item in manifest:
        digest.update(f"{item.root.source}\0{item.path}\0{item.content_sha256}".encode())
        if not item.enabled:
            digest.update(b'\0ASSET_DISABLED_BY_OWNER')
    for error in errors:
        digest.update(repr(error).encode())
    for package in packages:
        digest.update(json.dumps(package.to_ref(), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


# LLM: 这里只校验名称和说明的必填与字符上限，失败抛出 ValueError；内容安全仍由独立 guard 判定。
# 函数用途: 拒绝缺少名称、说明或超过元数据长度限制的技能卡片。
def _validate_card(card: SkillCard) -> None:
    if not card.name:
        raise ValueError("missing name")
    if len(card.name) > _NAME_MAX_CHARS:
        raise ValueError(f"name exceeds {_NAME_MAX_CHARS} characters")
    if not card.description:
        raise ValueError("missing description")
    if len(card.description) > _DESCRIPTION_MAX_CHARS:
        raise ValueError(f"description exceeds {_DESCRIPTION_MAX_CHARS} characters")


# LLM: 仅筛选根内路径的目录深度和隐藏祖先；符号链接越界还须由 manifest 解析阶段拒绝。
# 函数用途: 判断候选技能文件是否处在允许扫描的可见目录层级内。
def _visible_skill_path(root: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    if len(relative.parts) - 1 > _MAX_SCAN_DEPTH:
        return False
    return not any(part.startswith(".") for part in relative.parts[:-1])


# LLM: 只从本根内路径推导缺省分类；独立skills/learned根保留learned，普通分类树保留目录链，平铺或越界回退general。
# 函数用途: 恢复技能根拆分前的目录分类语义，不修改元数据或来源。
def _derived_category(root: Path, path: Path) -> str:
    try:
        rel_parts = path.relative_to(root.resolve(strict=False)).parts
    except ValueError:
        return "general"
    if root.name == "learned" and root.parent.name == "skills":
        return "learned"
    return "/".join(rel_parts[:-2]) or "general"


# LLM: 去重键同时包含来源与解析后的绝对路径，同路径不同来源不会合并，首次出现的顺序保持不变。
#   公开受管根自身是链接时保留原受管路径：发现按 lstat 语义拒绝它，与管理员刷新同一判定，不跟去链接目标。
# 函数用途: 规范化技能根路径并按来源和路径稳定去重。
def _dedupe_roots(roots: list[SkillRoot]) -> tuple[SkillRoot, ...]:
    result: list[SkillRoot] = []
    seen: set[tuple[str, str]] = set()
    for root in roots:
        key = (root.source, str(root.path.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            managed_link = root.source in _PUBLIC_SKILL_SOURCES and os.path.islink(root.path)
            result.append(SkillRoot(Path(os.path.abspath(root.path)) if managed_link else Path(key[1]), root.source))
    return tuple(result)


# LLM: 只提取字典 finding 中的非空 code；没有可用代码时给出通用拒绝说明，不重新解释 guard 决策。
# 函数用途: 将安全门的结构化发现汇成逗号分隔的错误说明。
def _guard_codes(decision: dict[str, object]) -> str:
    findings = decision.get("findings") if isinstance(decision, dict) else []
    codes = [str(item.get("code") or "") for item in findings if isinstance(item, dict)]
    return ",".join(code for code in codes if code) or "guard denied"


# LLM: 错误保留原候选路径、来源和调用方给出的代码及消息，不在封装时重试发现或吞掉原因。
# 函数用途: 为技能发现或加载失败构造带来源身份的错误记录。
def _error(root: SkillRoot, path: Path, code: str, message: str) -> SkillLoadError:
    return SkillLoadError(path=str(path), code=code, message=message, source=root.source)


def _dir_anchor_tag(raw_path: str) -> str:
    try:
        info = step_looks.entry(raw_path)
    except OSError:
        return "missing"
    if info is None:
        return "missing"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return "non_dir"
    return f"{info.st_dev}:{info.st_ino}:{info.st_mode}"


def _subpath_entry_kind(target: Path, stat_memo: dict[Path, str]) -> str:
    cached = stat_memo.get(target)
    if cached is not None:
        return cached
    try:
        mode = step_looks.kind(target)
    except OSError:  # absent: 看不了的那一级由完整的解析给出准确的报错
        stat_memo[target] = "other"
        return "other"
    if mode is None:
        kind = "enoent"
    elif stat.S_ISLNK(mode):
        kind = "symlink"
    elif stat.S_ISDIR(mode):
        kind = "dir"
    else:
        kind = "file"
    stat_memo[target] = kind
    return kind


def _resolve_subpath_beneath(
    base: Path,
    parts: tuple[str, ...],
    stat_memo: dict[Path, str],
) -> tuple[Path, bool]:
    current = base
    for index, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            return base.joinpath(*parts).resolve(strict=False), False
        candidate = current / part
        kind = _subpath_entry_kind(candidate, stat_memo)
        if kind == "enoent":
            return candidate.joinpath(*parts[index + 1:]), True
        if kind in ("symlink", "other"):
            return base.joinpath(*parts).resolve(strict=False), False
        current = candidate
        if kind == "file" and index + 1 < len(parts):
            return current.joinpath(*parts[index + 1:]), False
    return current, False


def _learning_registry_status(home_paths: object) -> str:
    try:
        raw_dir = home_paths.owner_skill_learning_dir
    except AttributeError:
        return "absent"
    if not raw_dir:
        return "absent"
    sig = _path_stat_signature(Path(raw_dir) / "registry.json")
    if len(sig) < 7 and sig[2] == errno.ENOENT:
        return "absent"
    return "present"


_DEFAULT_ROOT_SIGNATURE_PART = _root_signature_part
_DEFAULT_PATH_STAT_SIGNATURE = _path_stat_signature


__all__ = ["SkillRoot", "SkillsService"]
