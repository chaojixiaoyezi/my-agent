# LLM: 已登记普通账号只由本工厂冷读启用账号、规范home与有限宿主运行白名单装配；不克隆管理员凭据、完全访问、扩展或路径覆盖，
#   宿主 MCP 只投影部署者逐条显式 shared_to_managed_users: true 的条目（Issue #213），子进程身份按受管 owner 注入。
#   原普通池对已登记账号的拒绝保持不变；本池独立准入，模型由owner自己的选择在每片解析。
#   池按精确代次键缓存，租用在池锁内原子登记，容量经原普通池公开pin共享；构造与关闭都在池锁外，旧代次待最后租用释放后关闭。
# 模块用途: 为受管派单与业务控制提供独立准入、有界租用的受限owner执行宿主。
from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..owner_scoped_pool import (
    PoolCapacityExceededError,
    SchedulerExits,
    _close_agent_mcp_clients,
    _resolved_max_agents,
    _SharedSlot,
)
from ..plugin_host.errors import HostAPIError
from ..settings.defaults import register_resident_owner_capacity
from ..settings.netns_egress_config import NETNS_DEPLOYMENT_KEYS

# 有限宿主运行白名单：只含时限、预算与产品开关。凭据、访问模式/写根/私网、扩展、路径覆盖、
# 提示文件与模型投影一律不复制；模型由受管用户自己的选择（或管理员显式共享的初始模型）逐片解析。
# MCP 不在白名单内整体复制，只经 _managed_shared_mcp_servers 投影显式共享的条目。
_HOST_OPERATIONAL_FIELDS = (
    "timezone", "week_start", "stream_enabled", "request_timeout",
    "provider_max_concurrent_requests", "max_tool_rounds", "max_parallel_tool_calls",
    "max_parallel_tool_calls_per_owner", "tool_http_timeout", "tool_shell_timeout", "tool_shell_output_max_chars",
    "tool_read_max_chars", "tool_output_preview_chars", "tool_output_externalize_min_chars",
    "input_media_max_bytes", "input_media_max_files", "input_image_max_pixels", "gateway_request_timeout",
    "gateway_processing_timeout_seconds", "gateway_request_max_attempts", "background_claim_ttl_seconds",
    "background_owner_workers", "gateway_global_inflight_limit",
    "owner_agent_pool_max_agents", "owner_agent_idle_seconds", "background_threads_per_owner",
    "owner_maintenance_scan_interval_seconds", "memory_curator_enabled", "log_level",
    *sorted(NETNS_DEPLOYMENT_KEYS),
)
# 可热调整且不参与执行代次的宿主标量，不能借此复制宿主的配置路径。
_OWNER_FIELDS = ("my_agent_home", "my_agent_owner_provider", "my_agent_owner_kind", "my_agent_owner_id")
_MISSING = object()
_ACCESSOR_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)


# LLM: 与原普通池拒绝条件同一集合：local/user、非main、合法UID且已在账号库登记；冷读不创建账号或目录，坏账号库原样报错。
# 函数用途: 返回受管普通用户UID，非受管owner返回None。
def managed_local_user_id(home_root, owner) -> str | None:
    if (getattr(owner, "provider", None) != "local" or getattr(owner, "owner_kind", None) != "user"
            or getattr(owner, "owner_id", None) == "main"):
        return None
    from ..plugin_host.owner_context import validate_local_user_id
    from ..user_space.local_user_store import LocalUserStore

    try:
        uid = validate_local_user_id(owner.owner_id)
    except HostAPIError:
        return None
    return uid if LocalUserStore(home_root).get(uid) is not None else None


# LLM: Issue #213：只投影宿主全局 mcp_servers 里部署者逐条写布尔 true 的 shared_to_managed_users 条目；
#   保留名 computer_use、非映射条目以及缺省、false、字符串或其它值一律不投影（失败关闭）。条目深拷贝，effect/审批声明原样保留；
#   配置 env 里的宿主保留身份键在子进程启动时剥离，身份由 MCP 启动层按本受管 owner 注入。
# 函数用途: 取出可共享给本地受管普通账号的宿主 MCP 服务表。
def _managed_shared_mcp_servers(host_options) -> dict:
    from ..tooling.computer_use_profile import COMPUTER_USE_MCP_SERVER_NAME

    servers = (host_options.get("mcp_servers") if isinstance(host_options, Mapping)
               else getattr(host_options, "mcp_servers", None))
    if not isinstance(servers, Mapping):
        return {}
    return {name: copy.deepcopy(entry) for name, entry in servers.items()
            if name != COMPUTER_USE_MCP_SERVER_NAME and isinstance(entry, dict)
            and entry.get("shared_to_managed_users") is True}


# LLM: 全新AgentConfig只接收白名单运行字段、显式共享的 MCP 条目与owner三字段；不经dataclasses.replace继承管理员配置。
# 函数用途: 构造受管owner的受限运行配置。
def managed_owner_config(home_root, owner, host_options):
    from ..settings.config import AgentConfig

    values = {}
    for name in _HOST_OPERATIONAL_FIELDS:
        value = host_options.get(name, _MISSING) if isinstance(host_options, Mapping) else getattr(host_options, name, _MISSING)
        if value is not _MISSING:
            values[name] = copy.deepcopy(value)
    return AgentConfig(**values, mcp_servers=_managed_shared_mcp_servers(host_options), my_agent_home=str(home_root),
                       my_agent_owner_provider="local", my_agent_owner_kind="user", my_agent_owner_id=owner.owner_id)


# LLM: 摘要只覆盖白名单、显式共享的 MCP 条目与owner字段，用于精确代次键；共享集合变化即换新代次，不是授权凭据。
# 函数用途: 计算受限运行配置的稳定摘要。
def managed_config_digest(config) -> str:
    values = {name: getattr(config, name) for name in (*_HOST_OPERATIONAL_FIELDS, "mcp_servers", *_OWNER_FIELDS)}
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# LLM: 独立准入：先签发原代次再构造全新受限Agent；构造后核owner/规范home/规范会话库，再复核代次，失败即关闭。
# 函数用途: 为一个已启用的受管普通用户构造受限owner执行Agent。
def prepare_managed_owner_runtime(home_root, owner, *, host_options):
    from ..core import SimpleAgent
    from ..user_space.local_user_store import LocalUserStore
    from ..user_space.managed_owner_generation import (
        issue_managed_owner_generation,
        require_agent_managed_owner_generation,
    )

    uid = managed_local_user_id(home_root, owner)
    if uid is None:
        raise HostAPIError("TARGET_DENIED", 403)
    store = LocalUserStore(home_root)
    config = managed_owner_config(home_root, owner, host_options)
    generation = issue_managed_owner_generation(store.root, uid, config_digest=managed_config_digest(config))
    home = store.owner_home(uid)
    agent = SimpleAgent(config, home.home_dir, workspace_roots=[home.home_dir], defer_mcp_connect=True)
    try:
        _require_managed_agent(agent, home)
        agent._managed_owner_generation = generation
        require_agent_managed_owner_generation(agent, "managed_runtime_prepare")
    except BaseException:
        _close_agent_mcp_clients(agent)
        raise
    return agent


# LLM: 实际Agent必须落在同一受管owner规范home及唯一规范会话库。
# 函数用途: 拒绝归属或存储漂移的受管Agent。
def _require_managed_agent(agent, home):
    from ..user_space.managed_dispatch_recovery import canonical_conversation_root

    paths = agent.home_paths
    if ((paths.owner_provider, paths.owner_kind) != ("local", "user")
            or Path(paths.owner_home_dir).resolve() != Path(home.home_dir).resolve()
            or Path(agent.conversation_store.storage.root).resolve() != canonical_conversation_root(home).resolve()):
        raise HostAPIError("HOST_NOT_READY", 503)


# LLM: 条目只在池锁内修改；retired条目离开缓存但保留租用计数，直到最后释放才关闭。
# 类用途: 记录一个受管代次实例、共享容量凭证与租用。
@dataclass(eq=False)
class _Entry:
    key: tuple
    agent: object
    slot: ExitStack
    pins: int = 0
    retired: bool = False
    used_at: float = field(default_factory=time.monotonic)


# LLM: 有界进程内受管池：精确代次键、池锁内原子租用、与原普通池共享容量；构造/等待/关闭均在池锁外，旧代次不被复用。
# 类用途: 为受管普通用户提供独立准入的受限Agent租用。
class ManagedOwnerPool:
    # LLM: shared_pool为原普通池，只经其公开pin占用名额。
    # 函数用途: 绑定账号根、宿主运行白名单来源与共享容量。
    def __init__(self, home_root, *, host_options, shared_pool=None, max_agents=None):
        self._root = Path(home_root)
        self._host_options = host_options
        self._shared = shared_pool
        if max_agents is None:
            max_agents = (host_options.get("owner_agent_pool_max_agents") if isinstance(host_options, Mapping)
                          else getattr(host_options, "owner_agent_pool_max_agents", None))
        self._max = _resolved_max_agents(max_agents)
        # 进程级按 owner 定界的派生缓存同样跟随受管池容量。
        register_resident_owner_capacity(self._max)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, _Entry] = OrderedDict()
        self._scheduler_exits = SchedulerExits()
        self._idle_scan: OrderedDict[tuple, None] = OrderedDict()
        self._by_agent: dict[int, _Entry] = {}
        self._leases = 0
        self._building: dict[tuple, Future] = {}

    # LLM: 只判断归属类别，不构造实例；已登记但停用的账号仍归本池并在准入时拒绝。
    # 函数用途: 判断owner是否由受管池服务。
    def handles(self, owner) -> bool:
        return managed_local_user_id(self._root, owner) is not None

    # LLM: 租用在命中或发布的同一池锁内登记，退出必归还；归属复核失败也先归还再抛出。
    # 函数用途: 原子取得并租用准确当前代次的受管Agent。
    @contextmanager
    def acquire_pinned(
        self, owner, *, force_reload: bool = False, hard: bool = True,
        resident_only: bool = False, touch: bool = True,
    ):
        if force_reload:
            self._retire_user(managed_local_user_id(self._root, owner))
        agent = self._acquire(owner, build=not resident_only, touch=touch)
        if agent is None:
            yield None
            return
        try:
            yield agent
        finally:
            self._release(agent, touch=touch)

    # LLM: 兼容原池查询口；返回前已归还本次租用，执行方必须另经acquire_pinned或pin。
    # 函数用途: 取得受管Agent并保持缓存，不持有租用。
    def get(self, owner, *, hard: bool = True, touch: bool = True, force_reload: bool = False):
        with self.acquire_pinned(owner, force_reload=force_reload, touch=touch) as agent:
            return agent

    # LLM: RC3：后台拍热分支专用，与 _acquire 同口径核当前受管账号代次（同时退役旧代次）；缓存无当前代即返回 None，
    #   不腾位、不构造、不等在途构造 Future；只读轮询不刷新空闲时刻，命中后立即归还临时租用。
    # 函数用途: 只取已缓存的当前代次受管Agent，冷或在建时返回 None。
    def get_cached_only(self, owner, *, hard: bool = True, touch: bool = True):
        agent = self._acquire(owner, build=False, touch=touch)
        if agent is not None:
            self._release(agent, touch=touch)
        return agent

    # LLM: 只接受本池仍登记的同一对象；已关闭或外来对象不能借pin复活。
    # 函数用途: 为已取得的受管Agent追加一次租用。
    @contextmanager
    def pin(self, agent, *, touch: bool = True):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            if entry is None or entry.agent is not agent:
                raise HostAPIError("HOST_NOT_READY", 503)
            self._pin_locked(entry)
        try:
            yield agent
        finally:
            self._release(agent, touch=touch)

    def _pin_locked(self, entry):
        entry.pins += 1
        self._leases += 1

    def has_agent_leases(self):
        with self._lock:
            return bool(self._leases)

    def is_agent_pinned(self, agent):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            return entry is not None and entry.agent is agent and bool(entry.pins)

    def has_hard_agent(self, agent):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            return entry is not None and entry.agent is agent and not entry.retired

    @contextmanager
    def pin_background(self, agent):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            resident = entry is not None and entry.agent is agent and not entry.retired
            if resident:
                self._pin_locked(entry)
        try:
            yield resident
        finally:
            if resident:
                self._release(agent, touch=False)

    def watch_scheduler(self, key, agent):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            if entry is None or entry.retired or entry.agent is not agent or entry.key[0] != key[2]:
                return False
            self._scheduler_exits.subscribe(key, agent)
            return True

    def planner_pending(self):
        with self._lock:
            return bool(self._leases or self._scheduler_exits.gone)

    def scheduler_exits(self):
        with self._lock:
            return self._scheduler_exits.take()

    # LLM: 只读快照，不续期、不构造。
    # 函数用途: 返回当前缓存的受管Agent，供原后台调度器同步。
    def hard_agents(self) -> list:
        with self._lock:
            return [entry.agent for entry in self._entries.values()]

    # LLM: 只读当前代次缓存，不构造、不租用、不续期；停用或无法证明当前权威时与 _acquire 一样退役已缓存代次。
    # 函数用途: 让后台调度判断受管owner冷热，冷owner交预热池构建。
    def peek(self, owner):
        from ..user_space.managed_owner_generation import current_managed_owner_key

        uid = managed_local_user_id(self._root, owner)
        if uid is None:
            return None
        digest = managed_config_digest(managed_owner_config(self._root, owner, self._host_options))
        try:
            key = current_managed_owner_key(self._root, uid, config_digest=digest)
        except HostAPIError:
            self._retire_user(uid)
            return None
        with self._lock:
            ready = self._retire_other_generations_locked(key)
            entry = self._entries.get(key)
        self._close(ready)
        return None if entry is None else entry.agent

    def detach_idle_user(self, uid):
        """账号锁下只摘除空闲实例；有构造或未归还租用时不改变池。关闭留给锁外。"""
        with self._lock:
            if (any(key[0] == uid for key in self._building)
                    or any(entry.key[0] == uid and entry.pins for entry in self._by_agent.values())):
                return None
            return [self._retire_locked(key) for key in tuple(self._entries) if key[0] == uid]

    # LLM: 只读计数，不代表持久任务完成。
    # 函数用途: 返回缓存、构造中与租用中的受管实例数。
    def gauges(self) -> dict[str, int]:
        with self._lock:
            return {"cached": len(self._entries), "building": len(self._building),
                    "pinned": sum(1 for entry in self._by_agent.values() if entry.pins)}

    def idle_scan_count(self) -> int:
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            return len(self._idle_scan)
        finally:
            self._lock.release()

    def scan_idle(self, cutoff: float):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if not self._idle_scan:
                return None
            key = next(iter(self._idle_scan))
            self._idle_scan.move_to_end(key)
            entry = self._entries[key]
            candidate = None if entry.pins or entry.used_at > cutoff else (key, entry, entry.used_at)
            return key, candidate
        finally:
            self._lock.release()

    def detach_idle(self, key, entry, used_at, *, blocking=True):
        if not self._lock.acquire(blocking=blocking):
            return None
        try:
            if self._entries.get(key) is not entry or entry.pins or entry.used_at != used_at:
                return None
            return self._retire_locked(key)
        finally:
            self._lock.release()

    def close_idle(self, detached):
        self._close(detached)

    # LLM: 交接只经调用方原提交门写入；本方法不构造Agent。
    # 函数用途: 为一个受管owner执行有界旧派单交接。
    def reconcile(self, owner, *, commit_transition):
        from ..user_space.local_user_store import LocalUserStore
        from ..user_space.managed_dispatch_recovery import reconcile_managed_dispatches

        uid = managed_local_user_id(self._root, owner)
        if uid is None:
            raise HostAPIError("TARGET_DENIED", 403)
        return reconcile_managed_dispatches(LocalUserStore(self._root).owner_home(uid), commit_transition=commit_transition)

    # LLM: 每次先冷读当前代次键；命中即锁内租用，同owner其它代次退役；同键构造合流等待在锁外，失败对等待者同样失败。
    #   build=False（RC3 仅缓存取用）在无当前代缓存时直接返回 None，不腾位、不构造、不等在途 Future。
    # 函数用途: 取得并租用当前代次的受管Agent。
    def _acquire(self, owner, *, build: bool = True, touch: bool = True):
        from ..user_space.local_user_store import LocalUserStore
        from ..user_space.managed_owner_generation import current_managed_owner_key

        uid = managed_local_user_id(self._root, owner)
        if uid is None:
            raise HostAPIError("TARGET_DENIED", 403)
        digest = managed_config_digest(managed_owner_config(self._root, owner, self._host_options))
        while True:
            # 与账号的停用、删除共用原短事务。仅在锁内登记租用或构造意图，不构造、不等待。
            try:
                with LocalUserStore(self._root).locked(("local_users", f"{uid}.json")):
                    key = current_managed_owner_key(self._root, uid, config_digest=digest)
                    agent, future, creator = None, None, False
                    with self._lock:
                        ready = self._retire_other_generations_locked(key)
                        entry = self._entries.get(key)
                        if entry is not None:
                            self._pin_locked(entry)
                            if touch:
                                entry.used_at = time.monotonic()
                                self._entries.move_to_end(key)
                            agent = entry.agent
                        elif build:
                            future = self._building.get(key)
                            if future is None:
                                room, evicted = self._make_room_locked()
                                ready.extend(evicted)
                                if room:
                                    future = self._building[key] = Future()
                                    creator = True
            except HostAPIError:
                self._retire_user(uid)
                raise
            self._close(ready)
            if agent is not None:
                return agent
            if not build:
                return None
            if future is None:
                raise HostAPIError("HOST_NOT_READY", 503, message="Managed owner pool capacity exhausted.")
            if creator:
                return self._build(key, owner, future)
            try:
                future.result()
            except HostAPIError:
                raise
            except Exception:
                raise HostAPIError("HOST_NOT_READY", 503) from None

    # LLM: 先在共享池占名额再构造；名额或构造失败释放已占名额并清预留，发布时若同键已存在则关闭多余实例。
    # 函数用途: 构造并发布一个受管代次实例，返回已租用的Agent。
    def _build(self, key, owner, future):
        slot = ExitStack()
        try:
            self._reserve_shared(slot)
            agent = prepare_managed_owner_runtime(self._root, owner, host_options=self._host_options)
        except BaseException as error:
            slot.close()
            with self._lock:
                if self._building.get(key) is future:
                    self._building.pop(key)
            future.set_exception(error)
            if isinstance(error, HostAPIError) or not isinstance(error, Exception):
                raise
            raise HostAPIError("HOST_NOT_READY", 503) from None
        actual = (key[0], *agent._managed_owner_generation.key[1:])
        surplus = None
        with self._lock:
            if self._building.get(key) is future:
                self._building.pop(key)
            ready = self._retire_other_generations_locked(actual)
            entry = self._entries.get(actual)
            if entry is not None:
                surplus = _Entry(actual, agent, slot)
            else:
                entry = self._entries[actual] = _Entry(actual, agent, slot)
                self._idle_scan[actual] = None
                self._by_agent[id(agent)] = entry
            self._pin_locked(entry)
            result = entry.agent
        future.set_result(result)
        self._close([*ready, *([surplus] if surplus is not None else [])])
        return result

    # LLM: 共享池满时先退役一个本池空闲实例再重试一次；仍满则作为未开始背压抛出。
    # 函数用途: 在原普通池实例预算内为新受管实例占一个名额。
    def _reserve_shared(self, slot):
        if self._shared is None:
            return
        for attempt in (0, 1):
            try:
                slot.enter_context(self._shared.pin(_SharedSlot()))
                return
            except PoolCapacityExceededError:
                with self._lock:
                    victim = next((key for key, entry in self._entries.items() if not entry.pins), None)
                    ready = [self._retire_locked(victim)] if victim is not None and attempt == 0 else []
                if not ready:
                    raise HostAPIError("HOST_NOT_READY", 503, message="Owner pool capacity exhausted.") from None
                self._close(ready)

    # LLM: 归还一次租用；退役且无人租用后在池锁外关闭。
    # 函数用途: 释放受管Agent租用。
    def _release(self, agent, *, touch: bool = True):
        with self._lock:
            entry = self._by_agent.get(id(agent))
            if entry is None or entry.agent is not agent:
                return
            entry.pins -= 1
            self._leases -= 1
            if touch:
                entry.used_at = time.monotonic()
            ready = []
            if entry.retired and not entry.pins:
                self._by_agent.pop(id(agent), None)
                ready.append(entry)
        self._close(ready)

    # LLM: 强制刷新或权威失效只退役当前缓存，不复用旧代次；仍有租用者待最后释放后关闭。
    # 函数用途: 退役一个受管UID的全部缓存代次。
    def _retire_user(self, uid):
        with self._lock:
            ready = [self._retire_locked(key) for key in tuple(self._entries) if key[0] == uid]
        self._close([entry for entry in ready if not entry.pins])

    # LLM: 调用方持池锁；同UID其它代次一律退役，仍有租用者延迟关闭。
    # 函数用途: 让新代次键取代同owner旧代次。
    def _retire_other_generations_locked(self, key):
        retired = [self._retire_locked(other) for other in tuple(self._entries) if other[0] == key[0] and other != key]
        return [entry for entry in retired if not entry.pins]

    # LLM: 调用方持池锁；本池上限含构造预留，只逐出无人租用的实例。
    # 函数用途: 为新构造腾出本池名额。
    def _make_room_locked(self):
        ready = []
        while len(self._entries) + len(self._building) >= self._max:
            victim = next((key for key, entry in self._entries.items() if not entry.pins), None)
            if victim is None:
                return False, ready
            ready.append(self._retire_locked(victim))
        return True, ready

    # LLM: 调用方持池锁；无人租用时同时移出身份索引，关闭留给锁外。
    # 函数用途: 将一个缓存条目标记为退役。
    def _retire_locked(self, key):
        entry = self._entries.pop(key)
        self._scheduler_exits.detach(("local", "user", key[0]))
        self._idle_scan.pop(key, None)
        entry.retired = True
        if not entry.pins:
            self._by_agent.pop(id(entry.agent), None)
        return entry

    # LLM: 只在池锁外调用；先关闭实例MCP，再释放共享容量名额。
    # 函数用途: 关闭退役受管实例并归还共享名额。
    def _close(self, entries):
        for entry in entries:
            try:
                _close_agent_mcp_clients(entry.agent)
            finally:
                entry.slot.close()


# LLM: 每个基础Gateway Agent一个受管池，容量与其原普通池共享；无原普通池的被动组合只受本池上限约束。
# 函数用途: 取得或创建受管业务执行池。
def managed_owner_pool_for_agent(base_agent) -> ManagedOwnerPool:
    pool = getattr(base_agent, "_managed_owner_pool", None)
    if pool is not None:
        return pool
    from ..settings.model_scope import deployment_model_config

    with _ACCESSOR_LOCK:
        pool = getattr(base_agent, "_managed_owner_pool", None)
        if pool is None:
            shared = None
            if getattr(base_agent, "root", None) is not None:
                from .request_worker import _owner_pool

                shared = _owner_pool(base_agent)
            pool = ManagedOwnerPool(base_agent.home_paths.root, host_options=deployment_model_config(base_agent),
                                    shared_pool=shared)
            base_agent._managed_owner_pool = pool
        return pool
