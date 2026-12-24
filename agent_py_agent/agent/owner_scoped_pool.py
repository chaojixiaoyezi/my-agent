# LLM: 原池管理进程内实例；已登记本地账号先经C冷读闸门，不能继承main配置，空闲回收不删资料。
# 原子owner租用在缓存命中/升级/发布的同一池锁内登记pin，显式对象pin仍保留原生命周期锁序。
# 模块用途: 按用户隔离资源、合并首次构建，并向 Gateway 提供带在途保护的空闲回收入口。
"""按 owner 隔离的 agent 池(多用户飞书 per-用户隔离 + 审计 #2/#13)。

本池按 OwnerIdentity 复用用户作用域实例；home、记忆和 local_store 继续按 owner 隔离。
HTTP、请求 worker 与后台调度共用同一池；只读状态使用 peek，不构建实例或续空闲期。
构建在锁外完成，同一身份的并发首次访问等待同一个 Future；持久任务不属于缓存生命周期。
"""

from __future__ import annotations

import contextvars
import dataclasses
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any

from .common import cache_capacity
from .common.capacity_profile import capacity_floor, derived_at_least
from .common.keyed_heap import KeyedHeap
from .delivery import RuntimeHealthProvider
from .settings.defaults import register_resident_owner_capacity

logger = logging.getLogger(__name__)


# 后台构造独立限流。已领取的交互请求受执行工位、在途准入和池实例预算约束。
# 有界槽位独立于池锁/运行中Agent租约，热命中和原并发执行不等待此槽位。
_OWNER_CONSTRUCTION_SLOTS = threading.BoundedSemaphore(
    1 if getattr(sys, "_is_gil_enabled", lambda: True)() else max(1, min(4, os.cpu_count() or 1)))

# 池的总实例容量沿唯一配置默认；显式max_agents及运行时config仍按原优先级覆盖。
#   S5-A：字段默认已是 auto（构造配置时归一），这里的兜底取该键的现值（auto 的下限）。
_DEFAULT_MAX_AGENT_COUNT = capacity_floor("owner_agent_pool_max_agents")


# LLM: S5-7 构造槽：Gateway 启动、首次构造 owner 之前调用一次，按 §2.2 取 max(现值, clamp(C/4, 4, 16))；
#   GIL 构建保持 1（并发构造只会争用受理线程，派生不改变这条理由）。只替换模块级信号量，进行中的构造仍持旧槽位。
# 函数用途: 按容量画像设定 owner 构造槽位数，返回实际槽位数。
def apply_owner_construction_slots() -> int:
    global _OWNER_CONSTRUCTION_SLOTS
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        return 1
    count = derived_at_least("owner_construction_slots", max(1, min(4, os.cpu_count() or 1)))
    _OWNER_CONSTRUCTION_SLOTS = threading.BoundedSemaphore(count)
    return count


# LLM: Exhaustion is transient local backpressure, not permission denial or a durable task failure.
# 类用途: 表示所有实例预算均被缓存、构建或在途退役对象占用。
class PoolCapacityExceededError(RuntimeError):
    """Owner agent pool live-instance capacity exhausted."""


class OwnerBuildPending(Exception):
    """只传递尚未完成的构造，唤醒后不能直接使用旧代对象。"""

    def __init__(self, owner, future: Future):
        super().__init__("owner build pending")
        self.owner = owner
        self.future = future


# LLM: Caller holds the pool mutex; a build reservation counts until atomically replaced by a cached result.
# 函数用途: 统一计算硬软、退役和构建中的实例预算。
def _pool_total_live_locked(pool) -> int:
    return len(pool._hard_agents) + len(pool._soft_agents) + len(pool._retired_agents) + len(pool._building)


# LLM: Caller holds the pool mutex; returned agents must only be closed after releasing it.
# 函数用途: 优先清除已无人租用的退役对象，防止陈旧条目占用容量。
def _pool_cleanup_retired_locked(pool) -> list[Any]:
    ready = []
    for identity, agent in tuple(pool._retired_agents.items()):
        if not pool._pins.get(identity):
            ready.extend(pool._retire_agent_locked(agent))
    return ready


# LLM: Never evict a pinned generation to fake available capacity; soft work cannot displace hard work.
# 函数用途: 构造前逐出未租用的软/硬实例，不能腾位时明确返回背压。
def _pool_make_room_locked(pool, *, hard: bool, extra: int = 1, exclude: tuple | None = None):
    ready = pool._cleanup_retired_locked()
    tables = (pool._soft_agents, pool._hard_agents) if hard else (pool._soft_agents,)
    while _pool_total_live_locked(pool) + extra > pool._max_agents:
        victim = next(((table, key, agent) for table in tables for key, agent in table.items()
                       if key != exclude and not pool._pins.get(id(agent))), None)
        if victim is None:
            return False, ready
        table, key, agent = victim
        table.pop(key)
        if table is pool._hard_agents:
            pool._idle_scan.pop(key, None)
            pool._forget_key(key, agent, hard=True)
        else:
            pool._forget_key(key, agent, hard=False)
        pool._last_used.pop(key, None)
        ready.extend(pool._retire_agent_locked(agent))
    return True, ready


# LLM: Reservation is atomic with budget checks; same-owner callers wait on one Future outside all pool/lifecycle locks.
# 函数用途: 只为真正有容量的新构造预留一个槽，缓存竞态命中不重复建实例。
def _pool_reserve_build(pool, key: tuple, *, hard: bool, spare_only=False, settlement=False):
    with pool._mcp_lifecycle_lock:
        with pool._lock:
            # 预热不等在途、不更新现有 LRU；已预留槽及退休租用都算占用，满池不为提示逐客。
            if spare_only and (key in pool._building or key in pool._hard_agents or key in pool._soft_agents
                               or _pool_total_live_locked(pool) >= pool._max_agents):
                return None, False
            future, creator, ready = _pool_reserve_build_locked(pool, key, hard=hard)
            # 只有收尾车道独自发起的冷构建才能拆环。普通读取或共用在建结果，永久让出这代的独占权。
            if settlement and creator:
                pool._private_settlements.add(key)
            else:
                pool._private_settlements.discard(key)
    pool._close_retired_agents(ready)
    if future is None and hard:
        raise PoolCapacityExceededError("owner pool live-instance capacity exhausted")
    return future, creator


# LLM: Caller holds lifecycle and pool mutexes; this step only changes cache/reservation bookkeeping, never performs MCP IO.
# 函数用途: 原子区分等待同owner、命中缓存和为真正新构造预留槽位。
def _pool_reserve_build_locked(pool, key: tuple, *, hard: bool):
    future = pool._building.get(key)
    if future is not None:
        return future, False, []
    existing = pool._hard_agents.get(key) or pool._soft_agents.get(key)
    if existing is not None:
        future = Future()
        future.set_result(existing)
        return future, False, []
    fits, ready = _pool_make_room_locked(pool, hard=hard)
    if not fits:
        return None, False, ready
    future = pool._building[key] = Future()
    return future, True, ready


# LLM: Reload is optional freshness, not authority to exceed the cap; an in-flight generation may be reused until it drains.
# 函数用途: 强制刷新前计算旧代退役成本，满池时复用原在途实例（仅在池锁与生命周期锁内计算退役名单）。
def _pool_reload_owner_locked(pool, key: tuple, *, hard: bool) -> list[Any]:
    with pool._lock:
        ready = pool._cleanup_retired_locked()
        existing = pool._hard_agents.get(key) or pool._soft_agents.get(key)
        replace = existing is not None
        if replace and pool._pins.get(id(existing)):
            replace, evicted = _pool_make_room_locked(pool, hard=hard, exclude=key)
            ready.extend(evicted)
        if replace:
            if pool._hard_agents.pop(key, None) is not None:
                pool._forget_key(key, existing, hard=True)
            pool._idle_scan.pop(key, None)
            if pool._soft_agents.pop(key, None) is not None:
                pool._forget_key(key, existing, hard=False)
            pool._last_used.pop(key, None)
            ready.extend(pool._retire_agent_locked(existing))
    return ready


# LLM: 仅由池退役路径在池锁外调用；异常软失败，只关闭该Agent的MCP客户端，不触碰用户后台进程会话。
# 函数用途: 安全释放离池实例的MCP资源，清理失败不影响原缓存和业务结果。
def _close_agent_mcp_clients(agent: Any) -> None:
    try:
        close_mcp = getattr(getattr(agent, "tools", None), "close_mcp_clients", None)
        if callable(close_mcp):
            close_mcp()
    except Exception:
        pass


# LLM: 仅在get与pin竞态使对象在进入pin前已被离池关闭时于池锁外调用；恢复其本次租用期内的MCP可用性。
# 函数用途: 清除已淘汰实例在进入租用前被提前置位的MCP关闭标记，最后一次pin释放时仍会再次退役关闭。
def _reopen_agent_mcp_clients(agent: Any) -> None:
    try:
        tools = getattr(agent, "tools", None)
        if tools is None:
            return
        reopen_mcp = getattr(tools, "reopen_mcp_clients", None)
        if callable(reopen_mcp):
            reopen_mcp()
            return
        closed_event = getattr(tools, "_mcp_closed", None)
        clear = getattr(closed_event, "clear", None)
        if callable(clear):
            lock = getattr(tools, "_mcp_prepare_lock", None)
            if lock is not None:
                with lock:
                    clear()
            else:
                clear()
    except Exception:
        pass


def _resolved_max_agents(value: Any) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        resolved = _DEFAULT_MAX_AGENT_COUNT
    return max(1, resolved if resolved > 0 else _DEFAULT_MAX_AGENT_COUNT)


# LLM: owner 身份只由宿主池提供；克隆前保留凭据来源的擦洗上界，不从用户属性构造配置权威。
# 函数用途: 为用户实例覆盖 owner 三字段，同时保留宿主环境来源的内部安全上界。
def _config_with_owner(base_config: Any, owner: Any) -> Any:
    """克隆基础 config,把 owner 三字段覆盖成该用户(其余配置原样继承)。"""
    from .settings.secret_ref import freeze_managed_secret_environment

    return dataclasses.replace(
        freeze_managed_secret_environment(base_config),
        my_agent_owner_provider=owner.provider,
        my_agent_owner_kind=owner.owner_kind,
        my_agent_owner_id=owner.owner_id,
    )


# LLM: owner只由原池提供；冷构造延迟MCP至首个run，已登记账号门及W bootstrap/home核验不变。
# 函数用途: 为原owner构造唯一Agent，W不能用热配置改变冻结根或返回另一owner实例。
def build_owner_scoped_agent(
    base_config: Any,
    root: Any,
    owner: Any,
    workspace_roots: Any,
    *,
    channel_runtime_health_provider: RuntimeHealthProvider | None = None,
    foreground: bool = False,
) -> Any:
    """按 owner 建一个作用域 SimpleAgent(独立 home/记忆/local_store)。延迟导入防循环。"""
    from .plugin_host.owner_context import require_unmanaged_pool_owner

    require_unmanaged_pool_owner(base_config, owner)
    from .core import SimpleAgent

    with nullcontext() if foreground else _OWNER_CONSTRUCTION_SLOTS:
        agent = SimpleAgent(
            _config_with_owner(base_config, owner),
            root,
            workspace_roots=workspace_roots,
            channel_runtime_health_provider=channel_runtime_health_provider,
            defer_mcp_connect=True,
        )
    _maybe_seed_feishu_call_name(base_config, owner, agent)  # 飞书首聊自动称呼,best-effort 永不抛
    # J17：作用域 agent 的模型调用账本在构造时已登记进进程准入表，Gateway 停机时一并关门结清（弱引用，逐出回收后自动消失）。
    return agent


def _maybe_seed_feishu_call_name(base_config: Any, owner: Any, agent: Any) -> None:
    """飞书用户首次建作用域 agent 时,用其飞书姓名填 USER.md 的"称呼"(空才填,全程 fail-open)。
    无通讯录权限/网络失败→称呼留空由 agent 自然询问;绝不因此影响 agent 创建。"""
    try:
        if getattr(owner, "provider", "") != "feishu":
            return
        home = getattr(agent, "home_paths", None)
        user_md = getattr(home, "owner_user_md", None)
        from .adapter.feishu_profile import (
            call_name_is_empty,
            fetch_feishu_display_name,
            seed_call_name,
        )

        if not user_md or not call_name_is_empty(user_md):
            return  # 文件不在 / 称呼已填 → 跳过
        from .settings.secret_ref import resolve_secret_ref

        app_id = resolve_secret_ref(getattr(base_config, "feishu_app_id", "") or "")
        app_secret = resolve_secret_ref(getattr(base_config, "feishu_app_secret", "") or "")
        open_id = str(getattr(owner, "owner_id", ""))
        observed_at_ms = time.time_ns() // 1_000_000
        name = fetch_feishu_display_name(app_id, app_secret, open_id)
        if name:
            if getattr(owner, "owner_kind", "") == "user":
                from .user_space.identity_store import remember_feishu_display_name

                remember_feishu_display_name(home, open_id=open_id, display_name=name, observed_at_ms=observed_at_ms)
            seed_call_name(
                user_md,
                name,
                repository=getattr(agent, "persona_repository", None),
            )
    except Exception:
        pass  # 绝不因 auto-name 失败影响 agent 创建


# LLM: Only inspect the two concrete cached roots; no scans, writes or worker materialization.
# 函数用途: 分别检查用户家和会话根，外置会话目录不能遮住家目录丢失。
def _missing_owner_home(agent: Any) -> Path | None:
    home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    storage = getattr(getattr(agent, "conversation_store", None), "storage", None)
    root = getattr(storage, "root", None)
    if isinstance(home, Path) and isinstance(root, Path) and home in root.parents and root.is_dir():
        return None  # 里面的会话目录在，主文件夹就在
    if isinstance(home, Path) and not home.is_dir():
        return home
    if isinstance(root, Path) and not root.is_dir():
        return home if isinstance(home, Path) else root
    return None


# LLM: 只给后台规划那一眼用。库的日志或主文件还在他的主文件夹里，主文件夹就没丢；同一步里规划马上要用这一眼比有没有新提交，
#   所以不另外多看。会话目录丢了由前台入口照旧核对和重建。
# 函数用途: 这个人自己的库还在原处。
def _own_database_there(agent: Any) -> bool:
    from .conversation.store_wakes import _kept_db_family_stamp
    from .runtime_db.schema import runtime_db_path

    home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)  # absent: 没有主文件夹的代理由原来的办法核对
    return isinstance(home, Path) and _kept_db_family_stamp(runtime_db_path(home)) not in (None, (None,))


# 只修复已核实 owner 的缓存实例。
# 函数用途: 沿唯一owner初始化入口修复已缓存实例的目录，冷读不会创建新用户或共享资源。
def _restore_cached_owner_home(pool, owner: Any, agent: Any) -> None:
    from .user_space.owner_resolver import ensure_owner_home

    pool._require_pool_owner(owner)
    ensure_owner_home(agent.home_paths.root, owner)
    agent.conversation_store.storage.ensure_dirs()


# LLM: 共享容量凭证只在原普通池的实例预算内占一个名额；不含工具、MCP或凭据，最后释放时原池关闭为空操作。
# 类用途: 让受管实例与普通实例共用同一实例上限。
class _SharedSlot:
    __slots__ = ("__weakref__",)


class SchedulerExits:
    """在原池锁内跟踪主拍已接管的精确实例。只有订阅过的键才产生一次退场通知。

    不持有实例。watch 只含当前成员，gone 只含上次主拍以来卸载的已订阅成员；
    发布订阅只在主拍消费通知后进行，两个集合分别以宿主容量为界。
    """

    def __init__(self):
        self.watch = {}
        self.gone = {}

    def subscribe(self, key, agent):
        identity = id(agent)
        self.watch[key] = identity
        self.gone.pop(identity, None)

    def detach(self, key):
        identity = self.watch.pop(key, None)
        if identity is not None:
            self.gone[identity] = key

    def take(self):
        gone, self.gone = self.gone, {}
        return gone


@dataclasses.dataclass(frozen=True, slots=True)
class DetachedSettlement:
    """已完成身份复核、从未发布给其他消费者的收尾实例。仅跨一次关闭交接。"""

    agent: Any
    runtime: Any = None


# LLM: 同owner合流及缓存寿命不变；已登记本地账号冷读闸门。
# 类用途: 复用用户智能体，减少并发首次访问重复初始化和历史用户常驻。
class OwnerScopedAgentPool:
    """按 OwnerIdentity get-or-create 作用域 agent;有界 LRU、线程安全、锁外构建。

    硬/软两级缓存(真机实锤:215 个 feishu 测试号的 curator 软活把 64 容量 LRU 灌满,
    真活 user-a 的 wake 硬事实被逐出饿死,父任务永不收口)。硬事实(待消费 wake/到期
    policy/未完成子代理/盯守路/调度活)必进池,满时优先逐软;软事实(curator 记忆策展)
    池满不进,且被后来的硬 owner 逐出——软活可以等,硬活不能饿死。请求路/盯守路默认
    硬(用户正在交互),后台 seed 路按发现的事实类别显式传 hard。"""

    # LLM: 原池锁只管缓存；生命周期锁仅协调退休判定与pin重开登记，MCP关闭/重开均在双锁外运行。
    # 函数用途: 绑定构建依赖并准备有界缓存、首次构建协调和活动租用计数。
    def __init__(
        self,
        base_config: Any,
        root: Any,
        *,
        workspace_roots: Any = None,
        max_agents: int | None = None,
        channel_runtime_health_provider: RuntimeHealthProvider | None = None,
    ) -> None:
        self._base_config = base_config
        self._root = root
        self._workspace_roots = workspace_roots
        # 显式入参 > config owner_agent_pool_max_agents > 兜底常量(千并发调参入口)。
        if max_agents is None:
            max_agents = getattr(base_config, "owner_agent_pool_max_agents", _DEFAULT_MAX_AGENT_COUNT)
        self._max_agents = _resolved_max_agents(max_agents)
        # 进程内缓存容量随已配置的并发槽位推导（只读现有配置，不新增配置键）。
        cache_capacity.configure_from_config(base_config)
        # 按 owner 分条目的进程级派生缓存（进程记录投影等）跟随本池常驻容量定界。
        register_resident_owner_capacity(self._max_agents)
        # Runtime health is process-scoped and read-only.  Keep the builder's four positional
        # arguments stable for test doubles while injecting that one shared provider explicitly.
        self._builder = partial(
            build_owner_scoped_agent,
            channel_runtime_health_provider=channel_runtime_health_provider,
        )
        self._hard_agents: OrderedDict[tuple, Any] = OrderedDict()
        self._scheduler_exits = SchedulerExits()
        # 反查只索引本池现有键；硬、软键总数受同一个池容量限制。
        self._hard_keys: dict[int, set] = {}
        self._soft_keys: dict[int, set] = {}
        # 扫描独立轮转，读取空闲候选不改变容量逐出的 LRU。
        self._idle_scan: OrderedDict[tuple, None] = OrderedDict()
        self._soft_agents: OrderedDict[tuple, Any] = OrderedDict()
        self._lock = threading.Lock()
        self._mcp_lifecycle_lock = threading.RLock()
        self._last_used: dict[tuple, float] = {}
        self._pins: dict[int, int] = {}
        self._planner_pins = OrderedDict()
        self._shared_slots = 0
        self._retired_agents: dict[int, Any] = {}
        self._mcp_closing: dict[int, threading.Event] = {}
        self._building: dict[tuple, Future] = {}
        self._private_settlements: set[tuple] = set()
        self._settlement_checks = OrderedDict()
        self._maintenance_readers = 0

    # LLM: Unleased lookup shares the canonical get path; execution callers use acquire_pinned, retaining owner and live-budget checks.
    # 函数用途: 只取得有界owner实例；业务租用另走原子入口，不能将本方法与稍后pin拼成原子操作。
    def get(self, owner: Any, *, hard: bool = True, touch: bool = True, force_reload: bool = False) -> Any | None:
        return self._get(owner, hard=hard, touch=touch, force_reload=force_reload, pin=False)

    def warm_settlement(self, owner):
        """主拍的纯收尾冷构建；配置扩展可能持有实例，按普通共享代处理。"""
        exclusive = (getattr(self._builder, "func", None) is build_owner_scoped_agent
                     and not getattr(self._base_config, "extension_plugins", ()))
        return self._get(owner, hard=True, touch=False, force_reload=False, pin=False, settlement=exclusive)

    def warm_if_room(self, owner):
        """只用现有空位提前构造预约实例。进入正常闲置回收轮转，首个真实访问前优先让位。"""
        self._require_pool_owner(owner)
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        agent = self._build_once(key, owner, hard=True, spare_only=True)
        self._require_pool_owner(owner)
        return agent

    # LLM: Normal hits pin at the original mutex boundary; recovery releases its temporary lease before reload and cleans up all errors.
    # 函数用途: 原子租用后检查目录；有容量则合流重建，在途满池按续作要求原地修复且不泄漏租用。
    def _get(self, owner: Any, *, hard: bool, touch: bool, force_reload: bool, pin: bool,
             foreground: bool = False, settlement=False) -> Any | None:
        self._require_pool_owner(owner)
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        if force_reload:
            with self._mcp_lifecycle_lock:
                ready = _pool_reload_owner_locked(self, key, hard=hard)
            self._close_retired_agents(ready)
        hit = self._get_cached(key, hard=hard, pin=pin, touch=touch)
        try:
            if hit is not None and _missing_owner_home(hit) is not None:
                if pin:
                    self._unpin(hit, touch=False)
                hit = None
                ready = []
                try:
                    with self._mcp_lifecycle_lock:
                        with self._lock:
                            current = self._hard_agents.get(key) or self._soft_agents.get(key)
                        missing_path = _missing_owner_home(current)
                        if missing_path is not None:
                            force_reload = True
                            logger.warning("OWNER_HOME_RECREATED owner=%s path=%s", key, missing_path)
                            ready = _pool_reload_owner_locked(self, key, hard=hard)
                        hit = self._get_cached(key, hard=hard, pin=pin, touch=touch)
                        if hit is not None and _missing_owner_home(hit) is not None:
                            _restore_cached_owner_home(self, owner, hit)
                finally:
                    if ready:
                        self._close_retired_agents(ready)
            if hit is None:
                if not hard and not self._room_for_soft():
                    return None
                hit = self._build_once(key, owner, hard=hard, pin=pin, foreground=foreground, settlement=settlement)
                if hit is not None and touch:
                    with self._lock:
                        if self._hard_agents.get(key) is hit or self._soft_agents.get(key) is hit:
                            self._last_used[key] = time.monotonic()
            self._require_pool_owner(owner)
        except BaseException:
            if pin and hit is not None:
                self._unpin(hit, touch=False)
            raise
        return hit

    def _require_pool_owner(self, owner):
        from .plugin_host.owner_context import require_unmanaged_pool_owner

        require_unmanaged_pool_owner(self._base_config, owner)

    # LLM: Builder/Future waits remain lock-external; waiters iteratively reacquire a current pinned cache entry, never recurse across evicted generations.
    # 函数用途: 合流并有界构造实例；旧代在醒来前已淘汰时循环重查，避免竞争累积调用栈。
    def _build_once(self, key: tuple, owner: Any, *, hard: bool, pin: bool = False,
                    foreground: bool = False, spare_only=False, settlement=False) -> Any | None:
        while True:
            future, creator = _pool_reserve_build(
                self, key, hard=hard, spare_only=spare_only, settlement=settlement,
            )
            if future is None:
                return None
            if creator:
                break
            if foreground and not future.done():
                raise OwnerBuildPending(owner, future)
            result = future.result()
            if not hard and not pin:
                return result
            hit = self._get_cached(key, hard=hard, pin=pin)
            if hit is not None:
                return hit
        try:
            options = {"foreground": True} if foreground else {}
            candidate = self._builder(self._base_config, self._root, owner, self._workspace_roots, **options)
            result = self._store(key, candidate, hard=hard, reservation=future, pin=pin, spare_only=spare_only)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                if self._building.get(key) is future:
                    self._building.pop(key)
                    self._private_settlements.discard(key)

    # LLM: Legacy explicit-object pin decides retirement/reopen under lifecycle-before-pool order, then closes/reopens MCP outside both locks.
    # 函数用途: 保护执行中的实例，并在最后一次释放后清理已淘汰实例的MCP资源；复活退役实例时仅等待其自身关闭结束。
    @contextmanager
    def pin(self, agent: Any, *, touch: bool = True, planner=False):
        identity = id(agent)
        reopen, closing = False, None
        with self._mcp_lifecycle_lock:
            with self._lock:
                if not planner:
                    self._private_settlements.difference_update(self._hard_keys.get(identity, ()))
                in_pool = identity in self._hard_keys or identity in self._soft_keys
                fits, ready = (True, []) if in_pool or identity in self._retired_agents else _pool_make_room_locked(self, hard=True)
                if fits:
                    self._pin_result_locked(agent, pin=True)
                if fits and not in_pool:
                    self._retired_agents[identity] = agent
                    closing_map = getattr(self, "_mcp_closing", None)
                    reopen = True
                    closing = closing_map.get(identity) if closing_map is not None else None
        try:
            self._close_retired_agents(ready)
            if not fits:
                raise PoolCapacityExceededError("owner pool live-instance capacity exhausted before pin")
            if reopen:
                if closing is not None:
                    closing.wait()
                _reopen_agent_mcp_clients(agent)
        except BaseException:
            if fits:
                self._unpin(agent, touch=False)
            raise
        try:
            yield agent
        finally:
            self._unpin(agent, touch=touch)

    # LLM: Release exactly one acquired pin; retire after the last lease and perform MCP IO outside the pool mutex.
    # 函数用途: 统一原子租用与显式pin的退出清理，业务异常不能遗留在途计数。
    def _unpin(self, agent: Any, *, touch: bool) -> None:
        identity, ready = id(agent), []
        with self._lock:
            count = self._pins[identity] - 1
            if count:
                self._pins[identity] = count
            else:
                self._pins.pop(identity, None)
                self._planner_pins.pop(identity, None)
                if isinstance(agent, _SharedSlot):
                    self._shared_slots -= 1
                if identity in self._retired_agents:
                    ready = self._retire_agent_locked(agent)
            if touch:
                for keys in (self._hard_keys, self._soft_keys):
                    for key in keys.get(identity, ()):
                        self._last_used[key] = time.monotonic()
        self._close_retired_agents(ready)

    # LLM: Cache hits/promotions and build publication increment pins under that same mutex; no business code runs on an evictable result.
    # 函数用途: 原子取得并租用owner实例，构造及等待Future不持池锁，退出或归属拒绝时归还租用。
    @contextmanager
    def acquire_pinned(self, owner: Any, *, force_reload: bool = False, hard: bool = True, foreground: bool = False):
        agent = self._get(owner, hard=hard, touch=True, force_reload=force_reload, pin=True, foreground=foreground)
        try:
            yield agent
        finally:
            if agent is not None:
                self._unpin(agent, touch=True)

    # LLM: Existing acquire callers now share atomic owner acquisition; soft refusal remains None and no capacity waiting is introduced.
    # 函数用途: 用一个上下文管理器取得并安全租用owner实例，不在池内等待容量。
    @contextmanager
    def acquire(self, owner: Any, *, hard: bool = True):
        with self.acquire_pinned(owner, hard=hard) as agent:
            yield agent

    # LLM: Caller holds self._lock; lazily create _mcp_closing for legacy tests constructing partial pools via object.__new__.
    # 函数用途: 返回或初始化在途 MCP 关闭登记表，确保绕过 __init__ 的测试双对象也能安全协同。
    def _mcp_closing_map_locked(self) -> dict[int, threading.Event]:
        closing = getattr(self, "_mcp_closing", None)
        if closing is None:
            closing = {}
            self._mcp_closing = closing
        return closing

    # LLM: Pending eviction lists do not authorize close; recheck live references under the same lock order as pin/store,
    # then run MCP close outside all pool locks while deduplicating concurrent closes per agent identity.
    # 函数用途: 在真正关闭前重查缓存与租用，锁外关闭离池实例的MCP资源并防止并发重复关闭。
    def _close_retired_agents(self, agents: list[Any]) -> None:
        for agent in agents:
            with self._mcp_lifecycle_lock:
                with self._lock:
                    closing_map = self._mcp_closing_map_locked()
                    ready = [] if id(agent) in closing_map else self._retire_agent_locked(agent)
                    done = threading.Event() if ready else None
                    if done is not None:
                        closing_map[id(agent)] = done
            if done is None:
                continue
            try:
                _close_agent_mcp_clients(agent)
            finally:
                with self._lock:
                    closing_map.pop(id(agent), None)
                done.set()

    # LLM: 调用方必须持池锁；身份仍被硬/软表引用则不退役，有pin时暂存强引用，无pin仅返回锁外待关闭列表。
    # 函数用途: 区分仍在池、等待最后租用释放和可以立即清理的实例，不在锁内关闭资源。
    def _retire_agent_locked(self, agent: Any) -> list[Any]:
        identity = id(agent)
        if identity in self._hard_keys or identity in self._soft_keys:
            return []
        if self._pins.get(identity, 0) > 0:
            self._retired_agents[identity] = agent
            return []
        self._retired_agents.pop(identity, None)
        return [agent]

    # LLM: Caller holds the pool mutex; MCP cleanup is deferred to the existing lock-external close path.
    # 函数用途: 清除无人租用的退役条目并返回待关闭对象。
    def _cleanup_retired_locked(self) -> list[Any]:
        return _pool_cleanup_retired_locked(self)

    # LLM: 候选只是缓存投影，调用者必须再验证持久事实及在途线程；过期不等于任务完成。
    # 函数用途: 返回超过空闲期限且无人租用的硬实例，不做磁盘读取。
    def idle_candidates(self, seconds: float) -> list[tuple[tuple, Any, float]]:
        cutoff = time.monotonic() - seconds
        with self._lock:
            rows = [(key, agent, self._last_used.get(key, 0.0))
                    for key, agent in self._hard_agents.items()
                    if self._last_used.get(key, 0.0) <= cutoff and not self._pins.get(id(agent))]
            self._private_settlements.difference_update(row[0] for row in rows)
            return rows

    # LLM: 保留原时刻/身份CAS及pin拒绝条件；引用移除后统一判退役，MCP关闭不能持池锁。
    # 函数用途: 回收同一空闲版本并清理其MCP资源，防止与新消息争用。
    def evict_idle(self, key: tuple, agent: Any, touched_at: float) -> bool:
        if self.detach_idle(key, agent, touched_at) is None:
            return False
        self.close_idle([agent])
        return True

    def _private_key_locked(self, agent):
        keys = self._hard_keys.get(id(agent))
        if keys and len(keys) == 1:
            key = next(iter(keys))
            if key in self._private_settlements and self._hard_agents.get(key) is agent:
                return key
        return None

    def private_settlement_key(self, agent):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._pins.get(id(agent)) or id(agent) in self._soft_keys:
                return None
            return self._private_key_locked(agent)
        finally:
            self._lock.release()

    def request_settlement_check(self, agent):
        """只排尚未外借的本代键，换代时和原轮转键一起移除；锁忙由常规扫描兜底。"""
        if not self._lock.acquire(blocking=False):
            return
        try:
            key = self._private_key_locked(agent)
            if key is not None:
                self._settlement_checks[key] = None
        finally:
            self._lock.release()

    def take_settlement_checks(self, limit):
        if not getattr(self, "_settlement_checks", None) or not self._lock.acquire(blocking=False):
            return ()
        try:
            rows = []
            for _ in range(min(limit, len(self._settlement_checks))):
                key, _ = self._settlement_checks.popitem(last=False)
                agent = self._hard_agents.get(key)
                if agent is not None and key in self._private_settlements and not self._pins.get(id(agent)):
                    rows.append((key, agent, self._last_used[key]))
            return rows
        finally:
            self._lock.release()

    def idle_scan_count(self) -> int:
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            return len(self._idle_scan)
        finally:
            self._lock.release()

    def scan_idle(self, cutoff: float):
        """前进一个轮转位置，返回键与可进一步复核的对象版本。"""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if not self._idle_scan:
                return None
            key = next(iter(self._idle_scan))
            self._idle_scan.move_to_end(key)
            agent = self._hard_agents[key]
            touched = self._last_used.get(key, 0.0)
            candidate = None if touched > cutoff or self._pins.get(id(agent)) else (key, agent, touched)
            return key, candidate
        finally:
            self._lock.release()

    def detach_idle(self, key: tuple, agent: Any, touched_at: float, *, blocking=True, settlement=False,
                    require_private=False) -> Any | None:
        """在池锁内逐出同一版本，关闭由调用方在锁外交给维护车道。"""
        if not self._lock.acquire(blocking=blocking):
            return None
        try:
            if (self._hard_agents.get(key) is not agent or self._pins.get(id(agent))
                    or self._last_used.get(key, 0.0) != touched_at):
                return None
            exclusive = (settlement and key in self._private_settlements
                         and len(self._hard_keys[id(agent)]) == 1 and id(agent) not in self._soft_keys)
            if require_private and not exclusive:
                return None
            if exclusive and self._maintenance_readers:
                # 维护快照尚可交接显式 pin。下拍再查，不清空别人正在读取的对象。
                return None
            self._hard_agents.pop(key)
            self._forget_key(key, agent, hard=True)
            self._idle_scan.pop(key, None)
            self._last_used.pop(key, None)
            return DetachedSettlement(agent) if exclusive else agent
        finally:
            self._lock.release()

    def close_idle(self, detached) -> None:
        self._close_retired_agents(detached)

    # LLM: Read-only polling may inspect an already-loaded owner, but it must not
    # create, promote, or LRU-touch an Agent. Real ingress/control paths continue
    # to use get(); otherwise idle clients can keep cold owners resident forever.
    # 函数用途: 只查看池里已经存在的用户 Agent；空闲状态刷新不会因此加载整套工具和记忆。
    # LLM: 被动查询仍不物化或touch；W必须先核原冻结分区，再核命中对象实际home，缺失仍返回None。
    # 函数用途: 只查看原池缓存，验证 owner 的本地账户边界。
    def peek(self, owner: Any, *, planner=False) -> Any | None:
        self._require_pool_owner(owner)
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            if not planner:
                self._private_settlements.discard(key)
            agent = self._hard_agents.get(key) or self._soft_agents.get(key)
        self._require_pool_owner(owner)
        return agent

    # LLM: RC3：后台拍热分支专用，复用 _get_cached 的硬命中、软升硬与 LRU；缓存缺失或家/会话目录丢失即返回 None，
    #   不修目录、不构造、不等同 owner 在途构造，自愈与重建留给预热池里的原 get。
    # 函数用途: 只取已可用的缓存实例，冷、在建或目录缺失时返回 None。
    def get_cached_only(self, owner: Any, *, hard: bool = True, touch: bool = True, planner=False) -> Any | None:
        self._require_pool_owner(owner)
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        hit = self._get_cached(key, hard=hard, touch=touch, planner=planner)
        if hit is None or not (planner and _own_database_there(hit)) and _missing_owner_home(hit) is not None:
            return None
        self._require_pool_owner(owner)
        return hit

    # LLM: Include reservations and retired leases; a pinned soft entry cannot be an eviction candidate.
    # 函数用途: 只读预检软活是否有可用落点，正式构造仍须锁内预留容量。
    def _room_for_soft(self) -> bool:
        with self._lock:
            return (_pool_total_live_locked(self) < self._max_agents
                    or any(not self._pins.get(id(agent)) for agent in self._soft_agents.values()))

    # LLM: Cache lookup, soft promotion and optional lease transfer share one mutex acquisition, before any evictor can observe the result.
    # 函数用途: 命中缓存时同步登记租用，不留下get返回后再pin的空窗。
    def _get_cached(self, key: tuple, *, hard: bool, pin: bool = False, touch: bool = False, planner=False) -> Any | None:
        with self._lock:
            if not planner:
                self._private_settlements.discard(key)
            primary = self._hard_agents if hard else self._soft_agents
            secondary = self._soft_agents if hard else self._hard_agents
            existing = primary.get(key)
            if existing is None:
                existing = secondary.get(key)
                if existing is None:
                    return None
                if hard:
                    secondary.pop(key)
                    self._forget_key(key, existing, hard=False)
                    primary[key] = existing
                    self._hard_keys.setdefault(id(existing), set()).add(key)
                    self._idle_scan[key] = None
                else:
                    primary = secondary
            primary.move_to_end(key)
            if touch:
                # 访问与空闲摘除在同一把锁上裁决；避免目录校验期间沿用旧空闲时刻。
                self._last_used[key] = time.monotonic()
            return self._pin_result_locked(existing, pin=pin)

    # LLM: Caller must hold the pool mutex and retain this result in a cache table; no lifecycle IO or reopening is needed.
    # 函数用途: 在缓存仍持有对象时登记一个租用，供命中和构建发布共用。
    def _pin_result_locked(self, agent: Any, *, pin: bool) -> Any:
        if pin:
            identity = id(agent)
            count = self._pins.get(identity, 0)
            if not count:
                if isinstance(agent, _SharedSlot):
                    self._shared_slots += 1
                else:
                    self._planner_pins[identity] = None
            self._pins[identity] = count + 1
        return agent

    def planner_pending(self):
        """不取走提示；在原池锁内观察当前租用、变更和退场。"""
        with self._lock:
            return bool(self._planner_pins or self._scheduler_exits.gone or len(self._pins) > self._shared_slots)

    def take_planner_pins(self, limit):
        """只交付从空闲变为租用的实例；末次归还也删去尚未消费的提示。"""
        with self._lock:
            pending = self._planner_pins
            return [pending.popitem(last=False)[0] for _ in range(min(limit, len(pending)))]

    # LLM: Lifecycle-before-pool order remains; consume reservation, publish/select and optionally pin before releasing the same pool mutex.
    # 函数用途: 存放初始化结果并回收被逐出或未采用实例的MCP资源，仍保护在途租用。
    def _store(self, key: tuple, agent: Any, *, hard: bool, reservation: Future | None = None,
               pin: bool = False, spare_only=False) -> Any | None:
        ready = []
        exhausted = False
        with self._mcp_lifecycle_lock, self._lock:
            owned = reservation is not None and self._building.get(key) is reservation
            if not owned or not hard or pin:
                self._private_settlements.discard(key)
            if owned:
                self._building.pop(key)
            # 双检期间多建的候选也须清理；若是同对象，退休检查会保留池内引用。
            existing = self._hard_agents.get(key)
            if existing is None:
                existing = self._soft_agents.get(key)
            if existing is not None:
                ready = self._retire_agent_locked(agent)
                result = existing
            else:
                if spare_only:
                    # 预留已撤销、换代或构造期间容量收紧：放弃本次候选，绝不逐出现有对象。
                    fits = owned and _pool_total_live_locked(self) < self._max_agents
                else:
                    fits, ready = _pool_make_room_locked(self, hard=hard)
                if not fits:
                    ready.extend(self._retire_agent_locked(agent))
                    result, exhausted = None, hard and not spare_only
                else:
                    self._last_used[key] = time.monotonic()
                    target = self._hard_agents if hard else self._soft_agents
                    target[key] = agent
                    if hard:
                        self._idle_scan[key] = None
                        self._hard_keys.setdefault(id(agent), set()).add(key)
                    else:
                        self._soft_keys.setdefault(id(agent), set()).add(key)
                    target.move_to_end(key, last=not spare_only)
                    # 同对象换键的旧引用不能导致仍在池的对象被关闭。
                    result = agent
            if result is not agent:
                self._private_settlements.discard(key)
            if result is not None:
                self._pin_result_locked(result, pin=pin)
        self._close_retired_agents(ready)
        if exhausted:
            raise PoolCapacityExceededError("owner pool live-instance capacity exhausted at publication")
        return result

    # LLM: Lock-consistent live budget includes construction reservations, never persistent-task completion authority.
    # 函数用途: 返回硬软缓存、在途退役和构建占用的总实例数。
    def gauges(self) -> dict[str, int]:
        with self._lock:
            return {"hard_count": len(self._hard_agents), "soft_count": len(self._soft_agents),
                    "retired_count": len(self._retired_agents), "pinned_count": len(self._pins),
                    "building_count": len(self._building), "total_live_instances": _pool_total_live_locked(self),
                    "max_agents": self._max_agents}

    # LLM: Read-only admission hint; the actual build/pin still reserves and rechecks under the pool mutex.
    # 函数用途: 判断原owner能否复用实例或有空间创建，不改变LRU、目录或池状态。
    def can_acquire(self, owner: Any) -> bool:
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            return (key in self._hard_agents or key in self._soft_agents or key in self._building
                    or _pool_total_live_locked(self) < self._max_agents
                    or any(not self._pins.get(id(agent)) for agent in (*self._soft_agents.values(), *self._hard_agents.values())))

    # LLM: Read-only gauge; does not touch LRU or create an agent.
    # 函数用途: 返回硬缓存实例数。
    @property
    def hard_count(self) -> int:
        return self.gauges()["hard_count"]

    # LLM: Read-only gauge; does not touch LRU or create an agent.
    # 函数用途: 返回软缓存实例数。
    @property
    def soft_count(self) -> int:
        return self.gauges()["soft_count"]

    # LLM: Read-only gauge; retired does not mean a persistent task has ended.
    # 函数用途: 返回等待在途租用结束的离池实例数。
    @property
    def retired_count(self) -> int:
        return self.gauges()["retired_count"]

    # LLM: Count distinct pinned agents, not the sum of nested leases.
    # 函数用途: 返回当前被租用的实例数。
    @property
    def pinned_count(self) -> int:
        return self.gauges()["pinned_count"]

    def _forget_key(self, key, agent, *, hard):
        self._private_settlements.discard(key)
        if checks := getattr(self, "_settlement_checks", None):
            checks.pop(key, None)
        if hard:
            self._scheduler_exits.detach(key)
        index = self._hard_keys if hard else self._soft_keys
        keys = index[id(agent)]
        keys.remove(key)
        if not keys:
            del index[id(agent)]

    def has_agent_leases(self):
        # 受管容量凭证仍占原预算，但驻留不说明这个 owner 在执行。
        with self._lock:
            return len(self._pins) > self._shared_slots

    def is_agent_pinned(self, agent):
        with self._lock:
            return not isinstance(agent, _SharedSlot) and bool(self._pins.get(id(agent)))

    def has_hard_agent(self, agent):
        with self._lock:
            return id(agent) in self._hard_keys

    @contextmanager
    def pin_background(self, agent):
        # 与原命中租用一样在同一把池锁内验证并计数。后台绝不复活已被逐出的旧代。
        with self._lock:
            resident = id(agent) in self._hard_keys
            if resident:
                self._pin_result_locked(agent, pin=True)
        try:
            yield resident
        finally:
            if resident:
                self._unpin(agent, touch=False)

    def active_count(self) -> int:
        with self._lock:
            return len(self._hard_agents) + len(self._soft_agents)

    def note_maintenance_use(self, agent):
        """维护从只读资格检查进入实际调用或结果不明，按普通外借处理，不能恢复私有位。"""
        with self._lock:
            self._private_settlements.difference_update(self._hard_keys.get(id(agent), ()))

    @contextmanager
    def maintenance_agents(self):
        # 两个既有只读快照的作用域可证，和普通调用者可持有任意久的快照分开。
        with self._lock:
            agents = [*self._hard_agents.values(), *self._soft_agents.values()]
            self._maintenance_readers += 1
        try:
            yield agents
        finally:
            with self._lock:
                self._maintenance_readers -= 1

    def active_agents(self) -> list[Any]:
        """当前缓存的所有作用域 agent 的线程安全快照(供后台循环逐 owner tick 唤醒消费)。

        硬表在前(硬事实 owner 先被 tick);返回列表副本(非内部视图),调用方遍历时不受
        并发 get/逐出影响;快照瞬时,遍历期间被逐出的 agent 仍在列表里(无害:多 tick 一次)。"""
        with self._lock:
            self._private_settlements.clear()
            return [*self._hard_agents.values(), *self._soft_agents.values()]

    def watch_scheduler(self, key, agent):
        """只订阅仍驻留的硬实例，换代只由原池锁裁决。"""
        with self._lock:
            if self._hard_agents.get(key) is not agent:
                return False
            self._scheduler_exits.subscribe(key, agent)
            return True

    def scheduler_exits(self):
        with self._lock:
            return self._scheduler_exits.take()

    def resident_scheduler_agent(self, key):
        """仅按登记增量查硬实例，和 hard_agents 一样不续租、不升级软实例。"""
        with self._lock:
            return self._hard_agents.get(key)

    # LLM: Background conversation/watch schedulers must only retain agents backed by
    # hard durable work; soft curator-only instances are admitted separately by worker slots.
    # 函数用途: 返回有前台请求、未完成任务或盯守事实的常驻 agent 快照。
    def hard_agents(self) -> list[Any]:
        """返回硬事实 agent 的线程安全快照，保持 LRU 顺序。"""
        with self._lock:
            self._private_settlements.clear()
            return list(self._hard_agents.values())

    # LLM: 仅移除精确软实例，硬升级仍使逐出无操作；pin暂存退休，MCP清理只能在池锁外。
    # 函数用途: 释放临时软实例并按最后租用时刻清理MCP，保留已升级或仍被其它池条目引用的对象。
    def evict_soft_agent_id(self, agent_id: int) -> bool:
        """按对象身份逐出软 agent；返回是否实际释放。"""
        with self._lock:
            matched_key = None
            for key, agent in self._soft_agents.items():
                if id(agent) == agent_id:
                    matched_key = key
                    break
            if matched_key is None:
                return False
            agent = self._soft_agents.pop(matched_key)
            self._forget_key(matched_key, agent, hard=False)
            self._last_used.pop(matched_key, None)
            ready = self._retire_agent_locked(agent)
        self._close_retired_agents(ready)
        return True


# 纯取消冷启动的并发驻留席位，含已登记但尚未构造的身份。
_COLD_SETTLEMENT_OWNER_COUNT = 8

@dataclasses.dataclass
class _DiscoveryRecords:
    seeded: int = 0


@dataclasses.dataclass
class _SchedulerDueCheck:
    projection: tuple
    empty: bool = False


_DISCOVERY_RECORD_SCOPE = contextvars.ContextVar("owner_registry_discovery_record", default=None)


# LLM: S4-5g：Gateway 自己的周期发现（后台主循环发现页、孤儿收敛播种）只是重复确认表内身份，不是新入站；
#   作用域只影响活动时刻，硬/软分层、LRU 次序、容量与退休重检完全不变。
# 函数用途: 在作用域内把登记表 record 标为后台发现补登记，不推进规划器看到的 owner 活动时刻。
@contextmanager
def discovery_record_scope():
    records = _DiscoveryRecords()
    token = _DISCOVERY_RECORD_SCOPE.set(records)
    try:
        yield records
    finally:
        _DISCOVERY_RECORD_SCOPE.reset(token)


# LLM: 登记本只投影近期身份，实例与执行租用由共享 owner 池管理，持久工作另有事实源。
# 类用途: 让真实入站和后台发现交换有界的活跃身份，不长期持有历史用户的完整实例。
class ActiveOwnerRegistry:
    """网关进程内"最近活跃 scoped owner"身份登记表(有界分层 LRU、线程安全)。

    只登记 OwnerIdentity(轻量,不持有 agent 实例),解决"请求 worker 与后台主代理循环各建自己的
    agent+owner 池、互不可见"的断裂:请求路解析出 scoped owner 时登记进来,后台循环据此快照逐 owner
    tick 唤醒(实例统一由共享 owner 池取得，可变回合字段沿线程局部合同隔离)。有界防无限涨(复用池同款
    "无界结构必有界"律);单 owner/未开 scoping 时永不登记 → 表空 → 后台只 tick base,行为不变。

    硬/软两层(与 OwnerScopedAgentPool 同款):硬事实(待消费 wake/到期 policy/未完成子代理/
    盯守路/调度活)必登记,满时优先逐软;软事实(curator 记忆策展)登记表满则跳过(返回 False),
    且被后来的硬 owner 逐出。请求路(入站交互)/到期任务默认硬;后台磁盘发现路按事实类别显式传。"""

    # LLM: 登记本只保存身份与最近写入时刻；它是唤醒发现的缓存，不持有 Agent 或任务状态。
    # 函数用途: 创建有界的最近活跃身份登记本。
    def __init__(self, *, max_owners: int = _DEFAULT_MAX_AGENT_COUNT, pace_settlements: bool = True) -> None:
        self._max_owners = _resolved_max_agents(max_owners)
        # 纯取消冷启动只占少数席位；排队的仅是身份，不放实例、不抢前台的登记位。
        self._settlement_limit = min(_COLD_SETTLEMENT_OWNER_COUNT, self._max_owners) if pace_settlements else 0
        self._settling = set()
        self._closing_settlements = set()
        self._settlement_queue = OrderedDict()
        # 二次核验沿用原单调时限；不持有实例、运行或清理回执。最多八批，满时留在原席位。
        self._settlement_rechecks = KeyedHeap()
        self._rechecking_owners = {}
        self._hard: OrderedDict[tuple, Any] = OrderedDict()
        self._soft: OrderedDict[tuple, Any] = OrderedDict()
        self._lock = threading.Lock()
        self._recorded_at: dict[tuple, float] = {}
        # S4-5g：owner 新活动时刻（真实入站、到期调度认领等），后台发现补登记不推进；后台规划器的空闲退避只看它。
        self._activity_at: dict[tuple, float] = {}
        self._planner_activity = OrderedDict()
        # 低频维护车道各自消费真实活动提示，不复制整张登记表。丢失只延至原磁盘轮转。
        self._view_activity = OrderedDict()
        self._migration_activity = OrderedDict()
        self._upgrade_activity = OrderedDict()
        # Independent coalescing reader: planner, orphan and curator never steal each other's activity.
        self._curator_due = KeyedHeap()
        self._curator_seq = 0
        self._soft_revisions = {}  # 仅保留在表键最近一份发现摘要。
        # B5B：上一次 record 里离表（被逐出、软满被拒）却留下时刻项的键（每次 record 至多一个）；
        #   下一次 record 开头只删这些，两张时刻表不再每次整表重建。
        self._unlisted: list[tuple] = []
        # 单一后台主拍消费。新增/待验证/轮转各只含当前硬成员；退场按订阅实例合并。
        self._scheduler_exits = SchedulerExits()
        self._arrivals: dict[tuple, Any] = {}
        self._checks: OrderedDict[tuple, bool] = OrderedDict()  # 真值表示待接管的真实活动；发现和安全轮转不能清除它
        self._audit: OrderedDict[tuple, None] = OrderedDict()
        self._activity_revision = 0
        self._main_pending = False
        self._scheduler_due_checks = OrderedDict()

    def claim_scheduler_due(self, key, projection, lease_until):
        """只接受同一到期、发表代次和上次租约下完成的空拍，离表后不持有 Agent。"""
        with self._lock:
            previous = self._scheduler_due_checks.pop(key, None)
            self._scheduler_due_checks[key] = _SchedulerDueCheck((*projection[:2], lease_until))
            if len(self._scheduler_due_checks) > self._max_owners + 1:
                self._scheduler_due_checks.popitem(last=False)
            return previous is not None and previous.empty and previous.projection == projection

    def begin_scheduler_check(self, key):
        with self._lock:
            previous = self._scheduler_due_checks.get(key)
            if previous is None:
                return None
            # 后到的旧拍只能完成自己的观察，不能替新租约或正在准备的下一拍证明空闲。
            check = _SchedulerDueCheck(previous.projection)
            self._scheduler_due_checks[key] = check
            return check

    # LLM: 每次真实入站/发现更新单调时刻，退休扫描必须重检，不能抹掉并发新登记。S4-5g：发现补登记作用域内只刷新
    #   登记时刻，不刷新活动时刻；两张时刻表随在表身份一起有界修剪。B5B：修剪只删上一次 record 记下的离表键
    #   （逐出或软满被拒），与原先每次开头按在表身份整表重建的结果完全相同，成本从 O(在表数) 降到 O(1)。
    # 函数用途: 记录用户的近期活动身份，按既有硬/软优先级维护容量。
    def record(self, owner: Any, *, hard: bool = True) -> bool:
        """登记 owner;返回是否在表内(软满拒入时 False)。硬:满时优先逐软再逐硬;软:满则拒。"""
        return self._record(owner, hard=hard)

    def record_discovered_soft(self, owner, revision):
        """同代已排队或已退避不再摸 LRU。新一代使旧工作票失效，即使该身份已经是硬成员。"""
        return self._record(owner, hard=False, soft_revision=revision)

    def record_settlement(self, owner):
        """只对冷的纯收尾硬事实限驻；离表或真实活动后由主拍原 FIFO 补位。"""
        return self._record(owner, hard=True, settlement=bool(self._settlement_limit))

    def settlement_only(self, key, *, timeout=0.0):
        # 规划、入站仍不等锁。只有冷构建工作者允许一次极短复核，不持锁进入池或 I/O。
        acquired = self._lock.acquire(timeout=timeout) if timeout else self._lock.acquire(blocking=False)
        if not acquired:
            return False
        try:
            return key in self._settling
        finally:
            self._lock.release()

    def _settlement_room(self):
        occupied = len(self._settling) + len(self._closing_settlements)
        return occupied < self._settlement_limit and len(self._hard) < self._max_owners

    def finish_settlement_close(self, version):
        """只归还本次已摘除版本所占的位，不改同一身份重新入场的登记。"""
        with self._lock:
            self._closing_settlements.discard(id(version))

    def _record(self, owner, *, hard, soft_revision=None, settlement=False):
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            if settlement and key not in self._hard:
                if key in self._rechecking_owners:
                    return False
                if self._settlement_queue or self._recheck_due() or not self._settlement_room():
                    # 超界只舍弃新提示，磁盘硬事实仍在，原发现页下轮会重报。
                    if len(self._settlement_queue) < self._max_owners:
                        self._settlement_queue.setdefault(key, owner)
                    return False
                self._settling.add(key)
            elif hard and not settlement:
                # 入站、到期和普通唤醒不排队，旧收尾提示不能把它再降级。
                self._settlement_queue.pop(key, None)
                self._settlement_rechecks.discard(key)
                self._rechecking_owners.pop(key, None)
                self._settling.discard(key)
            return self._record_locked(owner, key, hard=hard, soft_revision=soft_revision, settlement=settlement)

    def _record_locked(self, owner, key, *, hard, soft_revision=None, settlement=False):
        for item in self._unlisted:
            if item not in self._hard and item not in self._soft:
                self._recorded_at.pop(item, None)
                self._activity_at.pop(item, None)
        self._unlisted.clear()
        now = time.monotonic()
        if soft_revision and self._soft_revisions.get(key) == soft_revision:
            token = self._curator_due.get(key)
            if token and (not token[0] or token[0] > now):
                return False
        self._recorded_at[key] = now
        discovery = _DISCOVERY_RECORD_SCOPE.get()
        active = not settlement and soft_revision is None and discovery is None
        if active:
            self._activity_at[key] = self._recorded_at[key]
            self._planner_activity[key] = None
            if len(self._planner_activity) > self._max_owners:
                self._planner_activity.popitem(last=False)
            self._activity_revision += 1
            if key in self._hard:
                self._checks[key] = True
            self._note_maintenance_locked(key, owner)
        if soft_revision:
            self._soft_revisions[key] = soft_revision
        if active or soft_revision or key not in self._curator_due or (hard and key in self._soft):
            self._curator_seq += 1
            self._curator_due.put(key, (0.0, self._curator_seq))
        if hard:
            existing = self._hard.get(key)
            if existing is not None:
                self._hard.move_to_end(key)  # LRU touch:最近活跃留到最后
                return True
            # 在原登记锁内统计新入表和软转硬；重访仍刷新 LRU 及退休重检时刻。
            if discovery is not None:
                discovery.seeded += 1
            self._soft.pop(key, None)  # 软 owner 升级为硬
            self._hard[key] = owner
            self._arrivals[key] = owner
            self._checks[key] = active
            self._audit[key] = None
            self._hard.move_to_end(key)
            if len(self._hard) + len(self._soft) <= self._max_owners:
                return True
            if self._soft:
                self._unlisted.append(self._soft.popitem(last=False)[0])
                self._curator_due.discard(self._unlisted[-1])  # 逐出最久未活跃的软 owner
            else:
                gone, _ = self._hard.popitem(last=False)
                self._unlisted.append(gone)
                self._curator_due.discard(gone)
                self._forget_scheduler(gone)
            self._soft_revisions.pop(self._unlisted[-1], None)
            return True
        existing = self._soft.get(key)
        if existing is not None:
            self._soft.move_to_end(key)
            return True
        if key in self._hard:
            self._hard.move_to_end(key)  # 已硬不降级,只刷新活跃位置
            return True
        if len(self._hard) + len(self._soft) >= self._max_owners:
            self._curator_due.discard(key)
            self._soft_revisions.pop(key, None)
            self._unlisted.append(key)  # 未入表，时刻项留到下一次 record 开头删
            return False  # 登记表满 → 软活等下一轮(绝不挤硬)
        if discovery is not None:
            discovery.seeded += 1
        self._soft[key] = owner
        self._soft.move_to_end(key)
        return True

    # LLM: 只移除检查开始前的身份版本；新入站/持久唤醒登记优先，不被旧空闲扫描抹掉。
    # 函数用途: 释放空闲用户的后台轮询登记，磁盘身份和历史保留。
    def discard_idle(self, key: tuple, touched_at: float, *, detach=None, blocking=True, closing=None,
                     recheck_at=None) -> bool:
        if not self._lock.acquire(blocking=blocking):
            return False
        try:
            if self._recorded_at.get(key, 0.0) > touched_at:
                return False
            if recheck_at is not None and (
                key not in self._settling or key not in self._hard or closing is None or detach is None
                or recheck_at <= time.monotonic()
                or len(self._rechecking_owners) >= min(self._max_owners, self._settlement_limit * 8)
            ):
                return False
            if detach is not None and not detach():
                return False
            if recheck_at is not None:
                self._rechecking_owners[key] = self._hard[key]
                self._settlement_rechecks.put(key, recheck_at)
            if closing is not None and key in self._settling:
                # 关闭实例在另一条车道上。摘除不是释放，不允许下批在关闭前叠加一整批。
                self._closing_settlements.add(id(closing))
            self._hard.pop(key, None)
            self._curator_due.discard(key)
            self._soft_revisions.pop(key, None)
            self._forget_scheduler(key)
            self._soft.pop(key, None)
            self._settlement_queue.pop(key, None)
            self._recorded_at.pop(key, None)
            self._activity_at.pop(key, None)
            self._planner_activity.pop(key, None)
            # 退休只停止常驻调度；尚未消费的有界提示不随实例失效。
            return True
        finally:
            self._lock.release()

    def curator_page(self, now, limit):
        """Peek due work without dequeuing the tail when worker capacity runs out."""
        with self._lock:
            due = self._curator_due
            if not due or due.first()[0][0] > now:
                return []
            page = []
            for key in due.top(limit):
                token = due.get(key)
                if token[0] > now:
                    break
                hard = key in self._hard
                page.append((key, token, self._hard[key] if hard else self._soft[key], hard))
            return page

    def defer_curator(self, key, token, deadline):
        with self._lock:
            if self._curator_due.get(key) == token:
                self._curator_seq += 1
                self._curator_due.put(key, (deadline, self._curator_seq))
                return key, self._curator_due.get(key)
            return None

    def take_planner_activity(self, limit):
        """只交付新入站/到期活动；登记表和原时刻仍供其他读者使用。"""
        with self._lock:
            pending = self._planner_activity
            return [pending.popitem(last=False)[0] for _ in range(min(limit, len(pending)))]

    def _forget_scheduler(self, key):
        self._settling.discard(key)
        self._arrivals.pop(key, None)
        self._checks.pop(key, None)
        self._audit.pop(key, None)
        self._scheduler_exits.detach(key)

    def watch_scheduler(self, key, owner, agent):
        with self._lock:
            if self._hard.get(key) is not owner:
                return False
            self._scheduler_exits.subscribe(key, agent)
            return True

    def scheduler_exits(self):
        with self._lock:
            return self._scheduler_exits.take()

    def take_arrival_activity(self, key, agent):
        # 超出复核分片的驻留到达可立即接管；只转交活动位，保留后续正常复核。
        with self._lock:
            if self._scheduler_exits.watch.get(key) == id(agent) and self._checks.get(key):
                self._checks[key] = False
                return True
            return False

    def _recheck_due(self):
        return bool(self._settlement_rechecks and self._settlement_rechecks.first()[0] <= time.monotonic())

    def planner_pending(self):
        """补登记也可能要求接管硬成员，不能只看用户活动代次。"""
        with self._lock:
            return bool(self._main_pending or self._planner_activity or self._arrivals or self._checks
                        or self._scheduler_exits.gone or (self._recheck_due() and self._settlement_room()))

    def activity_revision(self):
        with self._lock:
            return self._activity_revision

    def note_main_activity(self):
        # 主身份有独立常驻调度器，不占 scoped LRU。活动戳与待规划位在原锁内一起发布。
        with self._lock:
            self._activity_at[("local", "main", "main")] = time.monotonic()
            self._activity_revision += 1
            self._main_pending = True

    def take_main_activity(self):
        with self._lock:
            pending, self._main_pending = self._main_pending, False
            return pending

    def contains(self, owner):
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            return key in self._hard or key in self._soft

    def has_members(self):
        with self._lock:
            return bool(self._hard or self._soft or self._settlement_queue or self._rechecking_owners)

    def scheduler_owner(self, key):
        with self._lock:
            return self._hard.get(key)

    def retry_scheduler_checks(self, keys, *, first=False, activated=()):
        with self._lock:
            for key in keys:
                if key in self._hard:
                    self._checks[key] = key in activated or self._checks.get(key, False)
                    if first:
                        self._checks.move_to_end(key, last=False)

    def scheduler_changes(self, limit, *, audit=False, activated=None):
        """交换本拍硬成员变更；冷构建、活动复核与磁盘安全轮转共用原分片。"""
        with self._lock:
            # 补位受原复核片及驻留空位双重限制。等待队列不参与每拍扫描，没有空位即停。
            for _ in range(min(limit, len(self._settlement_queue) + len(self._rechecking_owners))):
                if not self._settlement_room():
                    break
                if self._recheck_due():
                    _, key = self._settlement_rechecks.first()
                    self._settlement_rechecks.discard(key)
                    owner = self._rechecking_owners.pop(key)
                elif self._settlement_queue:
                    key, owner = self._settlement_queue.popitem(last=False)
                else:
                    break
                self._settling.add(key)
                self._record_locked(owner, key, hard=True, settlement=True)
            arrivals, self._arrivals = self._arrivals, {}
            gone = self._scheduler_exits.take()
            if audit:
                for _ in range(min(limit, len(self._audit))):
                    key = next(iter(self._audit))
                    self._audit.move_to_end(key)
                    self._checks.setdefault(key, False)
            # 先给本拍新增留一个复核位置，其余继续 FIFO，安全轮转积压不能挡住新到期。
            checks = {}
            for key in islice(arrivals, min(1, limit)):
                self._checks.move_to_end(key, last=False)
            for _ in range(min(limit, len(self._checks))):
                key, active = self._checks.popitem(last=False)
                if active and activated is not None:
                    activated.add(key)
                checks[key] = self._hard[key]
            return arrivals, gone, checks

    def _note_maintenance_locked(self, key, owner):
        for pending in (self._view_activity, self._migration_activity, self._upgrade_activity):
            pending[key] = owner
            pending.move_to_end(key)
            if len(pending) > self._max_owners:
                pending.popitem(last=False)

    def note_completed_turn(self, owner):
        """只刷新维护车道，不延长实例租期，不改变后台调度优先级。"""
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            self._note_maintenance_locked(key, owner)

    def take_view_activity(self):
        with self._lock:
            return self._view_activity.popitem(last=False)[1] if self._view_activity else None

    def take_upgrade_activity(self):
        with self._lock:
            return self._upgrade_activity.popitem(last=False)[1] if self._upgrade_activity else None

    def take_migration_activity(self):
        with self._lock:
            return self._migration_activity.popitem(last=False)[1] if self._migration_activity else None

    def snapshot(self) -> list[Any]:
        """全部在表 owner(硬先软后),按 LRU 活跃序。"""
        with self._lock:
            return [*self._hard.values(), *self._soft.values()]

    def hard_snapshot(self) -> list[Any]:
        """仅在表硬 owner 快照，供低频策展与孤儿对账读取。"""
        with self._lock:
            return list(self._hard.values())

    def soft_snapshot(self) -> list[Any]:
        """仅在表软 owner 快照，供低频策展读取。"""
        with self._lock:
            return list(self._soft.values())


_SHARED_REGISTRY_LOCK = threading.Lock()


def shared_active_owner_registry(agent: Any) -> ActiveOwnerRegistry:
    """取或建挂在共享网关 agent 上的活跃 owner 登记表(双检锁,多循环并发首次只建一个)。

    请求 worker 循环与后台主代理循环都拿同一个 context.agent 调本函数 → 拿到同一个登记表实例:
    请求路 record、后台路 snapshot,跨线程共享的只是身份(轻量),不是 agent。"""
    existing = getattr(agent, "_active_owner_registry", None)
    if existing is not None:
        return existing
    with _SHARED_REGISTRY_LOCK:
        existing = getattr(agent, "_active_owner_registry", None)
        if existing is None:
            config = getattr(agent, "config", None)
            max_owners = getattr(config, "owner_agent_pool_max_agents", _DEFAULT_MAX_AGENT_COUNT)
            # 显式关闭空闲退休时没有补位来源，保留既有 LRU 驱动，不能积下永远拿不到席位的身份。
            existing = ActiveOwnerRegistry(max_owners=max_owners,
                                           pace_settlements=getattr(config, "owner_agent_idle_seconds", 60) != 0)
            agent._active_owner_registry = existing
        return existing
