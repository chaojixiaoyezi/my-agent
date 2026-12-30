# LLM: owner恢复仍保pending/旧lease与真实输入/日终；待确认候选不单独成为新策展工作，修改须联测owner/curator/确认合同。
# 模块用途: 从原owner结构事实恢复后台活跃登记；内部状态类型不再转导给CLI，不替候选授执行或发布权。
# LLM: 本地普通用户与provider共享发现分页及快照，local/main仍由原base tick；不跟随本地链接或创建目录。
# LLM: 子代理正事实随未完游标生灭；页签名复用同源工作区选择并覆盖locator、目标存在性和两处runtime库。
"""磁盘级 owner 唤醒发现:治「盯守转非阻塞后睡死叫不醒」的登记表易失性。

真机实锤(接手文档 §1):scoped owner 的到点唤醒(progress policy)/待处理唤醒信号
(wake signal)都持久化在该 owner 自己的会话存储里,但后台主代理循环只 tick「进程内
最近活跃 owner 登记表」里的 owner——登记表是易失的(网关重启清零、LRU 逐出),且只有
新入站请求才补记。长盯守的非阻塞挂起期恰恰没有新请求:网关一重启,policy 到点后
永远无人消费,盯守中途停摆(u-mix-6 现场:policy enabled、next_due_at 过期 2 万秒,
spool 攒 445 个候选没人读)。

本模块从磁盘发现启用的进度策略、待处理唤醒信号和在册未完成的子代理或普通任务。
后台循环用这些结构化事实恢复活跃 owner 登记表，使任务在重启或实例逐出后仍可续跑。

分页发现使用可丢弃的临时SQLite排序投影：一次最多消费128个目录项，内存页缓存固定。
首次尚未枚举完整时返回空准备页和非空续扫游标；完成后按身份键直接取limit+1。
新增/删除目录使下一片重新核对，长期兜底也分片推进；查询从不创建owner目录。

事实判定(``_owner_fact_kind``)同样按"结构化签名 + 时间边界"复用:签名覆盖 owner home
下判定读取的路径；小目录和活跃状态每轮现读，大目录稳定终态复用最多60秒，
历史消息复用最多1秒并始终检查最近32条和60秒内修改项；目录增删及链接原子替换立即失效;
时间驱动的转变(policy 与 job 到点、策展 interval/退避/日终)由判定时算出的
最近边界兜住,另有 ``_FACT_TTL_SECONDS`` 兜底。缓存只对"判定本身足够贵"的 owner 生效
(见 ``_FACT_MIN_CACHED_SECONDS``):空/安静 owner 的判定比签名还便宜,为它们维护签名是负收益。
缓存未命中、签名不可读或判定异常一律回退现读,判定逻辑本身没有第二份实现。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISLNK, S_ISREG
from typing import Any, Literal

from .common import nofollow_fs, step_looks
from .common.bounded_byte_cache import ShardedByteBudgetCache
from .common.cache_freshness import (
    CACHE_TRUST_AGE_SECONDS,
    cache_entry_trustworthy,
    cache_stat_signature,
)
from .common.capacity_profile import derived_cache_budget_bytes
from .common.cleanup_calendar import DAY_SECONDS
from .common.directory_lock import locked_private_directory
from .common.home_paths import owner_run_storage_key
from .common.json_io import LocalIOBudgetExpired, check_io_deadline, read_private_text
from .common.nofollow_fs import (
    open_directory_beneath,
    read_bytes_beneath,
    read_text_beneath,
    write_bytes_atomic_beneath,
)
from .common.step_looks import step_real_path
from .contracts.optimization_contracts import StoreSchemaNewerError
from .contracts.storage_lane_budget import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
)
from .conversation.models import THREAD_TASK_LINK_ACTIVE_STATUS, ProgressPolicy, WakeSignal
from .conversation.store_wakes import _kept_db_family_stamp, _kept_stamp_trustworthy
from .conversation.task_state import conversation_task_link_is_terminal
from .gateway_parts.io import update_json_file_atomic
from .io.sqlite_probe import probe_file_signature as _file_signature
from .io.sqlite_probe import quiescent_sqlite_probe
from .io.sqlite_scope import sqlite_request_scope
from .io.verified_read_cache import resolve_directory_cached
from .local_storage.owner_read_index import (
    MAX_SCHEDULE_ROOT_COUNT,
    OwnerReadIndex,
    acknowledge_pending_projection_changes,
    pending_projection_changes,
    pending_schedule_stamp,
)
from .memory_store import curator_models as _curator_models
from .memory_store.curator_state import (
    curator_model_sources,
    curator_retry_deadline,
    curator_source_revision,
)
from .path_access_policy import real_path
from .runtime_db.current_obligations import _RUN_OPEN, has_orphan_obligations, open_attempt
from .runtime_db.operations import EXEC_LOCK_SCOPE_PREFIX, exec_lock_scope
from .runtime_db.recovery_guard import classify_sqlite_operational_error
from .runtime_db.repository import (
    _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS,
    _QUIESCENT_ATTEMPT_STATUSES,
    AGENT_RUN_TERMINAL_STATUSES,
    RuntimeRepository,
    _orphan_created_has_no_execution,
    _preview_task_run_agent_tree,
    _quiescent_nonterminal_agent_runs,
)
from .runtime_db.schema import runtime_db_path, runtime_evidence_paths
from .runtime_db.user_interrupt import user_interrupt_resume_until
from .runtime_errors import DataCorruptionError
from .user_space import kept_files
from .user_space.directory_paging import directory_page
from .user_space.kept_file_families import FAMILIES, resolve_kept_dir_ref, resolve_kept_path
from .user_space.owner_directory_index import OwnerDirectoryProjection
from .user_space.owner_quiet_revisions import QuietOwnerRevisions, SourceWatch
from .user_space.run_workspace import FinishRunWorkspaceRequest, finish_run_workspace

_LOGGER = logging.getLogger(__name__)
_DISCOVERY_CURATOR_CONFIG = ContextVar("owner_discovery_curator_config", default=None)
_WAKE_REPAIR_TICK = ContextVar("owner_wake_repair_tick", default=None)
_DISCOVERY_DB_ERROR_HANDLER: ContextVar[Any] = ContextVar("owner_discovery_db_error_handler", default=None)
# 本次判定含未读完的页、没读出的来源、在册执行或进程内退避；结论照常返回，下一轮必须重读。
_FACTS_UNSETTLED = ContextVar("owner_facts_unsettled", default=False)
# 发现页收集完整判定的最早重判时刻（墙钟）。独立调用不收集，空表表示没有可复用的结论。
_FACTS_VALID_UNTIL = ContextVar("owner_facts_valid_until", default=None)

_PROVIDER_BUCKET_KINDS = {"users": "user", "groups": "group"}
# LLM: local 用户的规范位置是 owners/local/<id>，owners/providers/local/users/<id> 是历史
# 遗留位置。同一身份在两处同时存在时，发现端在旧位置看到事实、消费端(resolve_owner_home)
# 只看规范位置，旧路径上的唤醒信号永远消费不到，Agent 被反复种入又反复逐出。因此枚举
# 跳过旧位置，只把它当「待迁移的旧位置」单独诊断：不种入、不删除、不扩大身份权限。
_LEGACY_LOCAL_PROVIDER = "local"
_LEGACY_LOCAL_USER_BUCKET = "users"
OwnerWakeCursor = tuple[str, str, str]

# 临时目录索引最多四份；每份SQLite页缓存固定1MiB，过期核对仍按128项推进。
# 目录元数据变化即时触发重新核对，TTL补充粗粒度时间戳下的外部变化。
_SNAPSHOT_TTL_SECONDS = 30.0
# wake 快照最多保留的条目数；快照只用于本轮判定，多了无意义。
_SNAPSHOT_MAX_ENTRY_COUNT = 4
_OWNER_HOME_SNAPSHOTS: OrderedDict[str, OwnerDirectoryProjection] = OrderedDict()
_SNAPSHOT_LOCK = threading.Lock()

# 事实判定缓存:同一 owner home 的硬/软事实结论,绑定"相关文件的结构化签名"(mtime_ns/尺寸/
# inode/条目名) + 时间边界。真机实锤:一页 19 owner 约 68.8ms,其中绝大部分花在
# _owner_fact_kind 逐盘读 policy/wake/curator/子代理/账本;而相邻 tick 之间这些文件通常
# 一个字节都没变。
#
# 复用要求两个上界同时成立:
#   ① 结构签名一致(owner home 下判定读到的每个文件/目录的 mtime_ns+size+inode+名字集合)
#      → 小目录/活跃文件的新增、删除和原地改写立即失效；大目录历史项由下面的
#        _DirectoryProjection 有界复核，目录变更与链接原子替换不等待兜底时间;
#   ② 未超过"最近一次可能因时间而改变结论的时刻"(policy 到期、job 到期、策展 interval/
#      退避/日终、执行权锁过期重探),且未超过兜底 TTL。
# 缓存只是投影:进程重启后为空;签名计算或读取异常一律回退现读,且绝不写缓存。
# 兜底 TTL:只兜"签名没覆盖到的变化"(粗粒度时间戳文件系统上的同尺寸原地改写、改钟)。
# 时间驱动的转变不靠它,而由判定时算出的最近边界收紧。取 600s 的理由:默认重扫间隔是
# gateway_loops.BACKGROUND_OWNER_WAKE_RESCAN_SECONDS=120s,TTL 若与之同量级则每两轮就现读一次、收益被抵消;
# 600s 下稳态每 5 轮重扫现读一次,同时把未建模风险的最大陈旧窗口钉死在 10 分钟内。
_FACT_TTL_SECONDS = 600.0
# 逐路径覆盖已足够的户只复核维护期限，覆盖不全的仍按原规则完整重看。
# measured: 12-26 在 1,144 人的真实数据上量过，复核一户约 175 到 570 次文件调用；半小时一轮要占每秒 110 到 360 次，六小时一轮不到 30 次。
# 签名一直没变的 owner 隔多久兜底复核一次；签名核对的是全部读源的代次，真有改动下一轮就看得到，不等它。
_SETTLED_RECHECK_SECONDS = 21600.0
# measured: 12-26 同一份数据，扫完一轮只歇两分钟时每秒约 800 次文件调用，一刻不停；每户摊一秒后只剩看一眼的二三十次。
# 整轮扫盘只兜底：本机各处的改动都另有通知。安静的人越多，两轮之间就歇得越久，每多一户多歇这么多秒。
_SWEEP_REST_PER_QUIET_OWNER_SECONDS = 1.0
# 条目上界按"一页 owner 数 × 若干页"取:太小时大 owners 目录会 LRU 抖动(实测 500 owner/页
# 时 256 条会让后半页每轮重新现读)。条目本身只有摘要与时刻,1024 条约 200KB。
_FACT_MAX_ENTRY_COUNT = 1024
# measured: 12-22 在 3.14.11t 上用 tracemalloc 实测每条 481 字节、满表 7.9MB；已知最大的真实数据副本为 11,399 户。
# 内存里最多保留多少个 owner 的安静依据；装不下的 owner 每轮照旧完整探测。
_SETTLED_OWNER_MAX_COUNT = 16_384
# measured: 12-22 在 Linux 3.14.11t 上核对 1024 条 3.5ms、2048 条 10ms，同机一户普通 owner 的完整判定约 7ms。
# 安静签名里单个目录最多逐个核对的记录数；更大的平铺历史核对起来已不比完整探测便宜，该户照旧完整探测。
_PROOF_DIRECTORY_MAX_COUNT = 1024
# measured: 12-24 量过的飞书用户和终端用户都是 23 个，整份单子约 1.6KB；重算一次签名约 160 次读取，路径再多就不比它便宜。
# 一户的安静依据最多记住多少个路径供下一轮逐个看；更多时照旧每轮重算签名。
_WATCHED_PATH_MAX_COUNT = 256
# 执行锁被占用时重新探测的间隔秒数；避免忙等锁释放。
_EXEC_LOCK_REPROBE_SECONDS = 30.0
# 自适应下限:现读判定比这个还快时不为它维护签名(签名要遍历目录元数据,可能比判定本身贵)。
# 判定的绝对耗时随机器负载等比变化,而签名与判定的开销比不变,所以固定阈值在这里是稳定的。
_FACT_MIN_CACHED_SECONDS = 3e-4
_OWNER_FACT_CACHE: OrderedDict[str, _OwnerFactCacheEntry] = OrderedDict()
_OWNER_FACT_LOCK = threading.Lock()
_OWNER_FACT_STATS: dict[str, int] = {
    "hit": 0,
    "miss": 0,
    "fallback": 0,
    "cheap": 0,
    "racing": 0,
    "unstable": 0,
}
_ACTIVITY_BINDINGS = {}
_ACTIVITY_BINDING_LOCK = threading.Lock()


def bind_owner_activity_index(owners_dir, index, *, sweep_seconds, freshness_seconds, note_owner=None, forget_owner=None,
                              on_sweep_complete=None, shared_sweep=False, curator_config_provider=None, note_quiet=None,
                              prepare_page=None, renew_maintenance=None):
    """只在组合根登记投影，不改变原发现器的调用签名或owner权限。"""
    binding = _ActivityDiscovery(owners_dir, index, sweep_seconds, freshness_seconds, note_owner, forget_owner,
                                 on_sweep_complete, shared_sweep=shared_sweep, note_quiet=note_quiet,
                                 prepare_page=prepare_page, renew_maintenance=renew_maintenance)
    binding.curator_config_provider = curator_config_provider
    with _ACTIVITY_BINDING_LOCK:
        previous = _ACTIVITY_BINDINGS.get(binding.key)
        _ACTIVITY_BINDINGS[binding.key] = binding
    if previous is not None:
        previous.close()
    return binding


@dataclass(frozen=True, slots=True)
class _WatchedSources:
    """签名没变时留下的路径：它们一个都没变，重算签名也还是那个，就不用再列目录、重算。"""

    paths: tuple[str, ...]  # 在这个人主文件夹里的只记后半段
    stamp: bytes  # 这些路径代次的摘要
    roots: tuple[Path, ...]
    revisions: tuple  # 不在磁盘上的代次：策展设置、各会话库的唤醒规划
    soft_revision: str
    absent: tuple[str, ...]  # 主文件夹里还没有的名字
    folder: tuple[int, ...]  # 确认这些名字都不在时主文件夹的代次；还没放稳时为空
    # 只代替部分路径的逐次核对，冷启动摘要仍由原有的全部路径生成。
    subscription: SourceWatch | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class _OwnerProof:
    """按读源划分同一份签名。运行库、工作区、任务关联是多个判据的共同输入。"""

    shared: bytes
    scheduler: bytes
    process: bytes
    curator: bytes
    maintenance: bytes


@dataclass(frozen=True, slots=True)
class _SettledOwner:
    """上次完整探测留下的可丢依据：读源签名没变、也没到重判时刻，才不必逐份重读。"""

    stamp: _OwnerProof
    since: float  # 单调时钟：首次见到这份签名
    kind: str
    until: float  # 墙钟：结论可能随时间改变的最早时刻
    expires: float  # 单调时钟：此后轮到时复核维护期限
    watched: _WatchedSources | None = None


@dataclass
class _FactReview:
    home: Path
    previous: _SettledOwner | None
    current: _OwnerProof | None
    until: float | None = None
    selective: bool = False

    def validation_paths(self, observing):
        # 新签全目录订阅必须在订阅之后读原件。其余只有已完整判定且未过期的来源可免复读。
        if not self.selective or observing or self.previous.stamp.scheduler != self.current.scheduler:
            yield "data/scheduler/store.json"
        if not self.selective or observing or self.previous.stamp.curator != self.current.curator:
            yield "memory/curator/state.json"


@dataclass
class _QuietLooks:
    """一页发现里只比签名的部分：有依据的 owner、已核对到期行的 owner、签名没变的结论。"""

    proven: list
    oldest: tuple | None  # 兜底完整重读每页只放行依据最旧的一户，否则整圈都停在它们身上
    revision: int  # 读取之前取得，迟到的结论盖不掉其间登记的新事实
    registered: dict | None = None
    rows: dict = field(default_factory=dict)
    soft_revisions: dict = field(default_factory=dict)
    digests: dict = field(default_factory=dict)
    notices_complete: bool = True


class _ActivityDiscovery:
    def __init__(self, owners_dir, index, sweep_seconds, freshness_seconds, note_owner, forget_owner,
                 on_sweep_complete=None, *, shared_sweep=False, note_quiet=None, prepare_page=None,
                 renew_maintenance=None):
        self.key = str(Path(owners_dir).resolve())
        self.index = index
        self.sweep_seconds = sweep_seconds
        self.freshness_seconds = freshness_seconds
        self.note_owner = note_owner
        self.forget_owner = forget_owner
        self.next_sweep_at = 0.0
        self.next_review_at = math.inf
        self.on_sweep_complete = on_sweep_complete
        self._sweep_failed = False
        # 只有同一 Gateway 的两条播种车道共用游标。独立调用者仍各自按传入位置翻页。
        self._shared_sweep = shared_sweep
        self._sweep_cursor = None
        self._priority_tail = None
        self._priority_cursor = None
        self._priority_refresh = False
        self.note_quiet = note_quiet
        self.prepare_page = prepare_page
        self.renew_maintenance = renew_maintenance
        self._settled = {}
        self.revisions = None
        self._source_feed = None
        self._can_subscribe = shared_sweep and sys.platform == "darwin"
        self._scan_stamp = None
        self._page_lock = threading.Lock()
        self._closed = threading.Event()

    def close(self):
        self._closed.set()
        with _ACTIVITY_BINDING_LOCK:
            if _ACTIVITY_BINDINGS.get(self.key) is self:
                del _ACTIVITY_BINDINGS[self.key]
        self._release_closed()

    def activate_revisions(self, source_current):
        # 冷启动仅在第一轮之前接入；已开始的分页不能把半轮观察当成完整覆盖。
        try:
            with self._page_lock:
                if (self._shared_sweep and not self._closed.is_set() and self.revisions is None
                        and self._source_feed is None and self._sweep_cursor is None and self.next_sweep_at == 0):
                    self.source_current = source_current
                    self.revisions = QuietOwnerRevisions.create(Path(self.key))
        finally:
            self._release_closed()

    def _release_closed(self):
        # 关闭不等慢页；若当前有人借用，最后离开的调用者负责归还描述符。
        if self._closed.is_set() and self._page_lock.acquire(blocking=False):
            try:
                self._drop_revisions()
                if self._source_feed is not None:
                    self._source_feed.close()
                    self._source_feed = None
            finally:
                self._page_lock.release()

    def _drop_revisions(self):
        old, self.revisions = self.revisions, None
        if old is not None:
            old.close()

    def _cover_sources(self, key, home, watched):
        # 共享目录、外部目录与 SQLite 文件照旧现查。打开再关掉 SQLite 文件可能撤销本进程的锁。
        if watched is None or not self._can_subscribe or len(watched.paths) <= 4:
            return watched
        feed = self.revisions
        if feed is None:
            if self._source_feed is None:
                self._source_feed = QuietOwnerRevisions.create(Path(self.key))
                self._can_subscribe = self._source_feed is not None
            feed = self._source_feed
        if feed is None or not feed.capacity:
            return watched
        paths, live = [], []
        # 给本人目录留一眼，另四眼直接核对。优先订阅浅层，少占嵌套目录句柄。
        for name in sorted(watched.paths, key=lambda path: path.count(os.sep)):
            if (os.path.isabs(name) or name.endswith((".db", ".sqlite3", "-wal"))
                    or ".." in name.split(os.sep) or len(paths) >= len(watched.paths) - 4):
                live.append(name)
            else:
                paths.append(name)
        if not paths:
            return watched
        from .user_space.admin_binding_publication import _darwin_local_volume

        stamp = _stamps_digest(_watched_stamp(os.path.join(home, path)) for path in live)
        subscription = feed.cover(key, home, paths, tuple(live), stamp, local_volume=_darwin_local_volume,
                                  entry=step_looks.entry)
        return replace(watched, subscription=subscription) if subscription is not None else watched

    def _forget_settled(self, key):
        old = self._settled.pop(key, None)
        if old and old.watched and old.watched.subscription:
            old.watched.subscription.close()
        return old

    def _poll_sources(self, feed):
        try:
            feed.poll()
            return True
        # keep: OWNER_SOURCE_EVENTS_UNAVAILABLE 撤销失效订阅，保留原件，交给下一页逐项核对。
        except OSError as exc:
            if feed is self.revisions:
                self._drop_revisions()
            else:
                feed.close()
                self._source_feed = None
            self.next_sweep_at = 0.0
            self._can_subscribe = False
            _LOGGER.warning("OWNER_SOURCE_EVENTS_UNAVAILABLE root=%s reason=%r 已恢复逐路径检查，请检查文件系统事件队列", self.key, exc)
            return False

    def _changes(self, database, started, limit):
        feed = self.revisions or self._source_feed
        if feed is None:
            return []
        if not self._poll_sources(feed):
            return None
        if feed is self._source_feed:
            return [] if self._priority_tail else feed.take(started, limit, time.time())
        try:
            if feed.database is not None and database != feed.database:
                raise OSError("activity generation changed")
            feed.database = database
            if self._sweep_cursor is None and (feed.topology is not None or started >= self.next_sweep_at):
                self._scan_stamp = _quiet_topology(feed.owners)
                if self._scan_stamp is None:
                    raise OSError("unverified owner topology")
                if feed.topology is not None:
                    if feed.deadlines or started >= self.next_sweep_at:
                        epoch = self.source_current()
                        if not epoch or (feed.deadlines and feed.source_epoch != epoch):
                            raise OSError("source projection changed")
                    if feed.topology == self._scan_stamp:
                        if started >= self.next_sweep_at:
                            self.next_sweep_at = started + self.sweep_seconds
                    elif feed.topology[0] != self._scan_stamp[0]:
                        raise OSError("owner tree replaced")
                    else:
                        self.next_sweep_at = started
            if feed.topology is not None and not self._priority_tail:
                return feed.take(started, limit, time.time())
        except Exception:
            self._drop_revisions()
            self.next_sweep_at = 0.0
        return []

    def upgrade_candidate(self, remaining):
        """只把无库票据当负提示；失代、争用或未完成则让原升级器接管整轮。"""
        # 不能把已有发现者的页拿走，争用时仅回退原有分页。
        if self.revisions is None or not self._page_lock.acquire(blocking=False):
            return NotImplemented
        try:
            feed = self.revisions
            if feed is None or self._closed.is_set() or feed.topology is None:
                return NotImplemented
            feed.poll()
            if remaining is None:
                if feed.topology != _quiet_topology(feed.owners):
                    return NotImplemented
                remaining = len(feed.storage)
            if not remaining or not feed.storage:
                return None, None
            key = next(iter(feed.storage))
            feed.storage.move_to_end(key)
            target = self._priority_target(feed.owners, key)
            if target is None:
                return NotImplemented
            return target.home_dir, remaining - 1
        except Exception:
            self._drop_revisions()
            self.next_sweep_at = 0.0
            return NotImplemented
        finally:
            self._page_lock.release()
            self._release_closed()

    def page(self, owners_dir, *, limit, after_cursor, priority_wake=False):
        try:
            return self._locked_page(owners_dir, limit, after_cursor, priority_wake)
        except Exception:
            # 已消费但未完成的变更不能随一次投影故障消失。
            with self._page_lock:
                self._drop_revisions()
            raise
        finally:
            self._release_closed()

    def _locked_page(self, owners_dir, limit, after_cursor, priority_wake):
        # 原 orphan 与后台 wake 车道可能同时取页。串行保护同代 sweep 提示；
        # 关闭只撤销登记并置位，不等待慢盘或锁中的读取。
        with self._page_lock:
            if self._closed.is_set():
                return OwnerWakeDiscoveryPage((), after_cursor, 0)
            if priority_wake and (self._priority_tail or self._priority_cursor):
                # 新到期时间可能落在旧续点之前；先续完原批，再从头检查一次，不能每次通知都重置。
                self._priority_refresh = True
            # 一页就是一步：大家共用的上级文件夹只看一次，同一个库只开一次。
            with step_looks.one_step(), sqlite_request_scope():
                if str(step_looks.step_real_directory(owners_dir)) != self.key:
                    raise ValueError(f"发现目录已换址，未使用旧登记表，请核对目录和上级链接后重新登记 {owners_dir}")
                return self._page(owners_dir, limit=limit, after_cursor=after_cursor)

    def _page(self, owners_dir, *, limit, after_cursor):
        from .owner_activity_index import next_hint_revision, owner_key

        # 同一登记表的两个消费者交替取下一片；晚到的旧续点不能重置本轮失败位或提前签完成。
        started = time.monotonic()
        if self._shared_sweep:
            after_cursor = self._sweep_cursor
        now = time.time()
        priority_cursor = self._priority_cursor
        tail = None
        review = False
        if self._shared_sweep:
            # 最后一页也可能分拍，不能只校验 SQL 续点而沿用旧库剩余的提示。
            database = self.index.wake_database_identity()
            changes = self._changes(database, started, limit)
            if changes is None:
                # 页首取不全，未消费任何优先项。按原续页节拍从头核查。
                self._sweep_cursor = None
                return OwnerWakeDiscoveryPage((), ("", "", ""), 0)
            # 两次扫盘之间按原间隔复核的只有有待办、有新动静、未判定和到期的户。
            # 安静的户都在扫盘那一轮里看，不能每分钟把所有人重排一遍。
            review = (self.revisions is None and after_cursor is None
                      and self.next_review_at <= started < self.next_sweep_at)
            if self._priority_tail and self._priority_tail[0] == database:
                priorities = self._priority_tail[1]
            else:
                priorities, priority_cursor = self.index.wake_priority_page(
                    now=now, facts_before=now - self.freshness_seconds, limit=limit,
                    after=priority_cursor, expected_database=database,
                    # 订阅尚未签完首轮目录时，变更队列还不能消费，保留原有的首轮复核。
                    include_stale=self.revisions is not None and self.revisions.topology is None)
                priorities = list(dict.fromkeys((*priorities, *changes)))
        else:
            priorities = self.index.priority_owners(now=now, facts_before=now - self.freshness_seconds, limit=limit)
        page = None
        if after_cursor is not None or started >= self.next_sweep_at:
            if after_cursor is None:
                self._sweep_failed = False
            try:
                page = discover_owner_home_page(owners_dir, limit=limit, after_cursor=after_cursor)
            except OSError:
                # 连分页本身都不可读时仍消费已取出的优先提示，并走同一轮末退避。
                page = OwnerHomeDiscoveryPage((), None, 0, incomplete=True)
            self._sweep_failed |= page.incomplete
        disk = page.targets if page else ()
        cursor = page.next_cursor if page else None
        seen, hard, soft, revisions, settling = set(), [], [], [], []
        keys = tuple(dict.fromkeys((*priorities, *(owner_key(target.identity) for target in disk))))
        if keys and self.prepare_page is not None:
            self.prepare_page(keys)
        proven = [key for key in keys if self._proven(key)]
        looks = _QuietLooks(proven, min(proven, key=lambda key: self._settled[key].expires, default=None),
                            next_hint_revision())
        if (self.revisions is None and self.note_quiet is not None and self.renew_maintenance is not None
                and len(self._settled) < _SETTLED_OWNER_MAX_COUNT):
            cold = [key for key in keys if key not in self._settled]
            if cold:
                try:
                    looks.digests = self.index.quiet_digests(cold)
                    proven.extend(looks.digests)
                # keep: 摘要损坏不能挡住待办，本页逐户现读且不签收本轮。
                except (OSError, sqlite3.Error) as exc:
                    self._sweep_failed = True
                    _LOGGER.warning("OWNER_QUIET_INDEX_UNREADABLE path=%s reason=%r "
                                    "未用冷启动摘要，本页逐户读取，请检查活动库", self.index.path, exc)
        # 每轮至少一对：不让常驻到期提示饿死未索引尾部，也不让旧目录阻塞优先提示。
        for offset in range(max(len(priorities), len(disk))):
            if self._shared_sweep and offset and (
                offset >= limit or time.monotonic() - started >= STORAGE_LANE_SLICE_MS / 1000
            ):
                if offset < len(priorities):
                    tail = database, priorities[offset:]
                if offset < len(disk):
                    cursor = _identity_cursor(disk[offset - 1].identity)
                break
            if self._closed.is_set():
                return OwnerWakeDiscoveryPage((), after_cursor, len(seen))
            pair = []
            if offset < len(priorities):
                hint = self._priority_hint(owners_dir, priorities[offset])
                if hint is not None:
                    pair.append(hint)
            if offset < len(disk):
                key = owner_key(disk[offset].identity)
                if self.revisions is None or key not in self.revisions.watched:
                    pair.append(disk[offset])
            for target in pair:
                key = owner_key(target.identity)
                if key in seen:
                    continue
                seen.add(key)
                kind = self._look(key, target, looks)
                if self._closed.is_set():
                    return OwnerWakeDiscoveryPage((), after_cursor, len(seen))
                if kind in ("hard", "settling"):
                    hard.append(target.identity)
                    if kind == "settling":
                        settling.append(target.identity)
                elif kind == "soft":
                    soft.append(target.identity)
                    revisions.append(looks.soft_revisions.get(key) or _soft_revision(target.home_dir))
        self._note_quiet_facts(looks)
        if not looks.notices_complete:
            # 丢失的通知也可能属于已翻过的户。保留原优先续点，磁盘续扫从头补核。
            cursor = None
            self._sweep_failed = self._priority_refresh = True
        if self._shared_sweep:
            self._priority_tail = tail
            self._sweep_cursor = cursor
            self._priority_cursor = priority_cursor
        if page is not None and cursor is None:
            completed = time.monotonic()
            rest = 0.0 if self._sweep_failed else _SWEEP_REST_PER_QUIET_OWNER_SECONDS * len(self._settled)
            if looks.notices_complete:
                self.next_sweep_at = completed + max(self.sweep_seconds, rest)
            self.next_review_at = completed + self.freshness_seconds if self.revisions is None else math.inf
            if self.revisions is not None:
                if self._sweep_failed or self._scan_stamp != _quiet_topology(self.revisions.owners):
                    self._drop_revisions()
                else:
                    self.revisions.topology = self._scan_stamp
                    self.revisions.audit_at = started + 60
            if not self._closed.is_set() and self.on_sweep_complete is not None:
                try:
                    self.on_sweep_complete(not self._sweep_failed)
                except Exception:
                    pass  # 辅助恢复失败不能抹掉本页已证明的原hard/soft事实。
        # 仅余提示时也让消费方下一拍续取；不能把提示续点当成新一轮磁盘发现。
        pending = bool(self._priority_tail or self._priority_cursor
                       or (self.revisions and self.revisions.pending(started, time.time()))
                       or (self._source_feed and self._source_feed.dirty))
        if review and not pending:
            self.next_review_at = time.monotonic() + self.freshness_seconds
        if cursor is None and (pending or self._priority_refresh):
            cursor = ("", "", "")
        if not pending:
            self._priority_refresh = False
        return OwnerWakeDiscoveryPage((*hard, *soft), cursor, len(seen), tuple(hard), tuple(soft), tuple(revisions),
                                      tuple(settling))

    def _proven(self, key):
        # 有目录通知的只因事件或抽查才被看到，须由完整探测重新订阅布局。
        return key in self._settled and (self.revisions is None or key not in self.revisions.watched)

    # 函数用途: 摘要只覆盖无待办且不随时间变化的判定。把本户路径、内存配置和逐个来源的代次一起绑定。
    def _quiet_digest(self, key, home, stamp, watched):
        body = ("owner-quiet-v1", self.key, key, str(home), stamp, watched)
        return hashlib.blake2b(repr(body).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()

    # 函数用途: 先按本进程读源重算，逐项可信且与上次完全一致才免读正文。维护和调度仍要重新布防。
    def _restore_quiet(self, key, home, digest):
        if len(self._settled) >= _SETTLED_OWNER_MAX_COUNT:
            return False
        sources = _ProofSources()
        started = time.time_ns() - step_looks.looked_ago_ns()
        stamp = _owner_fact_signature_or_none(home, partial(_owner_proof_digest, sources=sources))
        if stamp is None:
            return False
        watched = _watch_sources(home, sources, started, soft=False)
        if watched is None or digest != self._quiet_digest(key, home, stamp, watched):
            return False
        if not self._renew_checked(key, home):
            return False
        now = time.monotonic()
        self._settled[key] = _SettledOwner(stamp, now, "none", math.inf, now + _SETTLED_RECHECK_SECONDS,
                                           self._cover_sources(key, home, watched))
        return True

    # 函数用途: 冷恢复和定期复核共用单户故障边界，不能让维护异常抹掉本页已发现的其他待办。
    def _renew_checked(self, key, home):
        try:
            self.renew_maintenance(key, home)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._sweep_failed = True
            self._forget_settled(key)
            _LOGGER.warning("OWNER_MAINTENANCE_RECHECK_FAILED home=%s reason=%r "
                            "本轮未签收，本户恢复完整登记，请检查维护记录和库权限", home, exc)
            return False
        return True

    def _look(self, key, target, looks):
        """依据仍成立就只比签名，否则完整探测。排队次序不变，排在前面的待办不等后面的签名。"""
        digest = None
        stamp, old = None, self._settled.get(key) if key in looks.proven else None
        if old is not None or key in looks.digests:
            if looks.registered is None:
                looks.registered = self.note_quiet(looks.proven)  # 到期行整页只读一次，第一次用到才读
            if (old is None and key in looks.registered and key in looks.digests
                    and self._restore_quiet(key, target.home_dir, looks.digests[key])):
                looks.rows[key] = "none"
                return "none"
            if old is not None and key in looks.registered:
                sources, started = None, time.time_ns() - step_looks.looked_ago_ns()
                if old.watched and (watch := old.watched.subscription):
                    # 页首之后也可能有外部提交。只消费即将核对的本人，其他通知保留在原优先队列。
                    if watch.valid:
                        looks.notices_complete = self._poll_sources(watch.feed)
                    watch.feed.dirty.pop(key, None)
                watched = _sources_unchanged(target.home_dir, old.watched) if old.watched is not None else None
                if watched is not None:
                    stamp = old.stamp
                    if watched.subscription and not watched.subscription.valid:
                        watched.subscription.close()
                        watched = self._cover_sources(key, target.home_dir, replace(watched, subscription=None))
                    if watched is not old.watched:
                        old = self._settled[key] = replace(old, watched=watched)
                else:
                    sources = _ProofSources()
                    stamp = _owner_fact_signature_or_none(target.home_dir, partial(_owner_proof_digest, sources=sources))
                current = time.monotonic()
                if (old.kind == "none" and old.until == 0 and stamp == old.stamp and sources is not None
                        and current - old.since >= _HISTORY_REVERIFY_SECONDS):
                    watched = _watch_sources(target.home_dir, sources, started, soft=False)
                    if watched is not None:
                        digest = self._quiet_digest(key, target.home_dir, stamp, watched)
                due = key == looks.oldest and current >= old.expires
                if (due and sources is None and self.renew_maintenance is not None
                        and stamp == old.stamp and time.time() < old.until):
                    # 定期复核仍每页一户。全部来源没变且事实还没到期，只剩进程内的维护提示要核对。
                    if self._renew_checked(key, target.home_dir):
                        self._settled[key] = replace(old, expires=current + _SETTLED_RECHECK_SECONDS)
                    due = False
                if stamp == old.stamp and time.time() < old.until and not due:
                    if sources is not None:
                        self._forget_settled(key)
                        watched = _watch_sources(target.home_dir, sources, started, soft=old.kind == "soft")
                        old = self._settled[key] = replace(old, watched=self._cover_sources(key, target.home_dir, watched))
                    if old.watched is not None:
                        looks.soft_revisions[key] = old.watched.soft_revision
                    looks.rows[key] = old.kind
                    return old.kind
        # 判断事实和登记期限都要问本人的库，这一次看完只开一次。
        with kept_files.readonly_probe_scope(target.home_dir, scope="user"):
            return self._probe(key, target, stamp, digest=digest)

    def _note_quiet_facts(self, looks):
        feed = self.revisions or self._source_feed
        if looks.rows and feed is not None:
            # 最后一户核完到整页登记之间也可能有写入。只过滤本页，晚到的通知留给下一页。
            looks.notices_complete = self._poll_sources(feed)
            if feed.dirty:
                looks.rows = {key: kind for key, kind in looks.rows.items() if key not in feed.dirty}
        if not looks.notices_complete:
            looks.rows.clear()
            return
        if looks.rows:
            try:
                self.index.note_facts_page([(key, False, kind == "soft") for key, kind in looks.rows.items()],
                                           revision=looks.revision)
            # keep: 与逐户登记失败同一处理：结论照常返回，本轮不签完成；核对时刻没刷新的下一页再看。
            except (OSError, sqlite3.Error):
                self._sweep_failed = True
        for key in looks.rows if self.revisions is not None else ():
            self.revisions.discard(key)
            self.revisions.finish(key, False, time.monotonic() + self.freshness_seconds)

    def _settle(self, key, home, old, stamp, started, kind):
        """只留下能证明的安静结论。签名须隔着读缓存的最长复用时间见过两次：判定所用的旧快照、同一刻度内的后续写入都不会漏掉。"""
        until = _FACTS_VALID_UNTIL.get().until
        same = old is not None and old.stamp == stamp
        if until is None:
            if same and old.kind == ("none" if kind == "unknown" else kind):
                self._settled[key] = old  # 这轮没读全，但读源与上次读全时相同，那次的依据仍然成立。
            return
        if len(self._settled) >= _SETTLED_OWNER_MAX_COUNT:
            return  # 表满时不挤掉仍然成立的依据，未入册的户照旧完整探测；失效的依据在各自探测时归还名额。
        if old is None and self.note_quiet is not None:
            # 第一次见到安静才算签名，忙户不为它核对任何目录。它晚于事实，只供下次比对，不直接采用。
            stamp, started = _owner_fact_signature_or_none(home, _owner_proof_digest), time.monotonic()
        if stamp is None:
            return
        since = old.since if same else started
        if started - since < _HISTORY_REVERIFY_SECONDS:
            until = 0.0
        self._settled[key] = _SettledOwner(stamp, since, kind, until, started + _SETTLED_RECHECK_SECONDS,
                                           old.watched if same else None)

    def _priority_hint(self, owners_dir, key):
        from .owner_activity_index import next_hint_revision

        if key == ("local", "main", "main"):
            return None  # 主身份由 base 车道单独驱动。
        # 在读取前取修订，避免迟到的失败覆盖并发发表的新事实。提示不参与磁盘全扫签收。
        revision = next_hint_revision()
        try:
            try:
                target = self._priority_target(owners_dir, key)
            except ValueError:
                target = None
            except (OSError, sqlite3.Error):
                self.index.note_facts(key, None, None, revision=revision)
                return None
            if target is not None:
                return target
            self._forget_settled(key)
            if self.revisions is not None:
                self.revisions.discard(key)
            try:
                if self.forget_owner is not None:
                    self.forget_owner(key)
            finally:
                self.index.forget_owner(key)
        except (OSError, ValueError, sqlite3.Error) as exc:
            _LOGGER.warning("owner priority hint repair deferred (%s)", type(exc).__name__)
        return None

    def _priority_target(self, owners_dir, key):
        identity = _identity(*key)
        if _identity_cursor(identity) != key:
            raise ValueError("noncanonical owner priority key")
        owners = Path(owners_dir)
        # 保持原有父目录规范化，owners 本身仍由逐段 lstat 核验。
        owners = step_real_path(owners.parent) / owners.name
        home = _canonical_owner_home(owners, identity)
        if home is None or _owner_directory_status(owners, home) is None:
            return None
        return OwnerHomeDiscoveryTarget(identity, home)

    def _observe_future_schedule(self, key, home, payload, publication):
        """只有来源、所有者与最早到期三方一致才可等通知。未完成的播种不沿用票据。"""
        from .scheduler.due_index import _earliest_due_at
        from .scheduler.repository import parse_scheduler_job, validate_scheduler_store

        if not isinstance(publication, tuple) or len(publication) != 2:
            return False
        epoch, published = publication
        if not epoch:
            return False
        owner = {"provider": key[0], "kind": key[1], "id": _pending_owner_id(home)}
        try:
            from .scheduler.monitor_state import cancellation_pending

            store = validate_scheduler_store(payload, None, owner)
            retired = (bool(store["jobs"]) and not store["runs"] and not store.get("stall_batch")
                       and not store.get("health_dispatch") and not store.get("health_due"))
            for identifier, raw in store["jobs"].items():
                job, error = parse_scheduler_job(raw, owner)
                if error or not job or job["job_id"] != identifier or cancellation_pending(job):
                    return False
                retired &= (job["status"] == "deleted" and job.get("next_run_at") == 0
                            and not job.get("pending_rounds"))
            now = time.time()
            due = _earliest_due_at(store, now=now)
        except Exception:
            return False  # 辅助确认失败：保留原有事实和有界复查。
        if retired and due == 0 and published is None:
            # The caller already witnessed the full vnode layout. Keep storage upgrades eligible,
            # but there is no timer to arm. A change or the existing paced audit rechecks the ledger.
            self.revisions.storage[key] = None
            return True
        return (math.isfinite(due) and due > now and due == published
                and self.revisions.remember_due(key, epoch, due))

    def _probe(self, key, target, stamp=None, *, digest=None):
        # note_facts 已按身份 UPSERT；无需在整页判定前逐个开库写入空占位。
        from .owner_activity_index import next_hint_revision

        revision = next_hint_revision()
        kind = "none"
        observed = quiet = False
        if self.revisions is not None:
            try:
                from .user_space.admin_binding_publication import _darwin_local_volume

                observed = self.revisions.begin(key, target.home_dir, local_volume=_darwin_local_volume)
            except (OverflowError, OSError):
                self._drop_revisions()
        old = self._forget_settled(key)
        if old is not None and stamp is None:
            # 先取签名再读事实：读期间的改写只会让下一轮对不上，不会留下过时的安静依据。
            stamp = _owner_fact_signature_or_none(target.home_dir, _owner_proof_digest)
        started = time.monotonic()
        review = _FactReview(target.home_dir, old, stamp)
        validity = _FACTS_VALID_UNTIL.set(review)
        try:
            kind = _owner_fact_kind(target.home_dir)
            # 原谓词为登记表容错会吞部分读取错误；idle投影不能把这些错误当False。
            scheduled = None
            for relative in review.validation_paths(observed):
                try:
                    value = json.loads(read_private_text(target.home_dir / relative))
                except FileNotFoundError:
                    continue
                if not isinstance(value, dict):
                    raise ValueError("owner fact store must be an object")
                if value.get("runs"):
                    observed = False
                if value.get("jobs"):
                    if relative == "data/scheduler/store.json":
                        scheduled = value
                    else:
                        observed = False
            if self._closed.is_set():
                return "none"
            publication = self.note_owner(key, target.home_dir) if self.note_owner is not None else None
            if kind == "unknown":
                self.index.note_facts(key, None, None, revision=revision)
            else:
                if digest is not None and kind == "none" and review.until == math.inf:
                    self.index.note_facts(key, False, False, revision=revision, digest=digest)
                else:
                    self.index.note_facts(key, kind in ("hard", "settling"), kind == "soft", revision=revision)
                quiet = observed and kind == "none"
                if quiet and scheduled is not None:
                    quiet = self._observe_future_schedule(key, target.home_dir, scheduled, publication)
                elif quiet and key in self.revisions.storage:
                    quiet = False  # 新识别的旁件布局仍须有可核实的账本与定时来源。
            self._settle(key, target.home_dir, old, stamp, started, kind)
        except Exception:
            self._sweep_failed = True
            try:
                self.index.note_facts(key, None, None, revision=revision)
            except Exception:
                pass  # 辅助索引故障不能抹掉已由原谓词证实的hard/soft事实。
        finally:
            _FACTS_VALID_UNTIL.reset(validity)
        if self.revisions is not None:
            self.revisions.finish(key, quiet, time.monotonic() + self.freshness_seconds)
        return kind


@dataclass(frozen=True)
class OwnerHomeDiscoveryTarget:
    identity: Any
    home_dir: Path


@dataclass(frozen=True)
class OwnerHomeDiscoveryPage:
    targets: tuple[OwnerHomeDiscoveryTarget, ...]
    next_cursor: OwnerWakeCursor | None
    scanned: int
    incomplete: bool = False


@dataclass(frozen=True)
class OwnerWakeDiscoveryPage:
    owners: tuple[Any, ...]
    next_cursor: OwnerWakeCursor | None
    scanned: int
    # 硬/软事实 owner 分开返回(seed 路硬先软后种入,软事实在池满时可以被等);
    # owners = hard + soft,保持旧「全部待唤醒 owner」语义。
    hard_owners: tuple[Any, ...] = ()
    soft_owners: tuple[Any, ...] = ()
    soft_revisions: tuple[str, ...] = ()
    # 硬事实子集。仅收尾的冷身份可以在登记本中排队，不丢失硬事实或改动软队列。
    settling_owners: tuple[Any, ...] = ()


@dataclass(frozen=True)
class OwnerWakeSeedPage:
    seeded: int
    next_cursor: OwnerWakeCursor | None
    scanned: int


@dataclass(frozen=True)
class _OwnerFactCacheEntry:
    """一次 _owner_fact_kind 判定的投影条目。

    LLM: ``signature_digest`` 是「相关文件结构化签名的折叠」——键来自磁盘事实(mtime_ns/
    size/inode/条目名)而不是上次结论;签名按 owner home 全量重算再折叠成定长摘要,只为让
    缓存条目有界(结构化签名本身可能上百项)。``valid_until`` 是 monotonic 时刻,同时受
    "最近一次可能因时间改变结论的时刻"与 _FACT_TTL_SECONDS 约束。命中要求两者都成立。
    类用途: 让同一 owner 在文件没变时不必每轮重读 policy/账本/子代理/策展状态。
    """

    signature_digest: str
    valid_until: float
    kind: str
    files: int


class _OwnerHomeDiagnosticLedger:
    """每进程一次的 owner home 位置诊断台账。

    LLM: 同一身份只占位一次，避免每轮扫描重复刷屏；条目数有上界（类属性），超限按最旧
    淘汰。台账只记「该不该报」，不做任何目录、身份或权限动作。
    类用途: 给「旧位置 / 双位置冲突」诊断提供一次性占位。
    """

    MAX_REPORTED = 256
    _reported: OrderedDict[str, None] = OrderedDict()
    _lock = threading.Lock()

    @classmethod
    def claim(cls, key: str) -> bool:
        """占位一次上报机会；该身份已上报过时返回 False。"""
        with cls._lock:
            if key in cls._reported:
                return False
            cls._reported[key] = None
            while len(cls._reported) > cls.MAX_REPORTED:
                cls._reported.popitem(last=False)
            return True



def _report_owner_wake_runtime_db_unreadable(owner_home: Path, exc: BaseException) -> None:
    """单个 owner 的 runtime.db 损坏或不可读时仅记录本户结构化诊断，绝不波及同页其它 owner。"""
    _FACTS_UNSETTLED.set(True)
    db_path = runtime_db_path(owner_home)
    if not _OwnerHomeDiagnosticLedger.claim(f"wake-runtime-db:{db_path}:{type(exc).__name__}"):
        return
    _LOGGER.warning(
        "OWNER_WAKE_RUNTIME_DB_UNREADABLE owner_home=%s path=%s error_type=%s reason=%s "
        "side_effects=not_started next_action=核对或恢复该用户runtime.db，其余用户继续正常发现",
        owner_home,
        db_path,
        type(exc).__name__,
        exc,
        extra={
            "owner_wake_diagnostic": {
                "code": "OWNER_WAKE_RUNTIME_DB_UNREADABLE",
                "owner_home": str(owner_home),
                "path": str(db_path),
                "error_type": type(exc).__name__,
                "reason": str(exc),
                "side_effects": "not_started",
                "next_action": "核对或恢复该用户runtime.db；同页其余用户照常发现",
            }
        },
    )


def discover_wake_pending_owners(owners_dir: str | Path, *, limit: int = 64) -> list[Any]:
    """扫 owners/{local,providers/<provider>/{users,groups}}/<id> 找「有待消费调度事实」的 owner。

    事实=任一会话存储根下:enabled 的 progress policy,或本人 runtime.db(kept_files 的
    user_wake_{urgent,normal} / user_ws_wake_{urgent,normal})及未迁移 wake_queue/{urgent,normal}
    里的待处理唤醒信号。返回 OwnerIdentity 列表(最多 limit 个)。base(local/main)
    不在此列——它恒被后台循环 tick,无需发现。
    """
    return list(discover_wake_pending_owner_page(owners_dir, limit=limit).owners)


def discover_wake_pending_owner_page(
    owners_dir: str | Path,
    *,
    limit: int = 64,
    after_cursor: OwnerWakeCursor | None = None,
    priority_wake: bool = False,
) -> OwnerWakeDiscoveryPage:
    """Return one bounded, ordered page without starving owners after the cap.

    LLM: 事实判定用的就是发现时给出的规范 home——发现端与消费端(pool.get ->
    resolve_owner_home / release_idle_owner_agents)看同一个目录,不会出现
    「旧位置发现、规范位置消费」的空转。
    """
    # 这里只查登记表。规范路径在拿到页锁后与该页的目录核对一起验，不在全局锁里逐级读两遍。
    with _ACTIVITY_BINDING_LOCK:
        activity = _ACTIVITY_BINDINGS.get(os.fspath(owners_dir))
    if activity is None:
        canonical = str(step_real_path(owners_dir))
        with _ACTIVITY_BINDING_LOCK:
            activity = _ACTIVITY_BINDINGS.get(canonical)
    if activity is not None:
        try:
            provider = getattr(activity, "curator_config_provider", None)
            token = _DISCOVERY_CURATOR_CONFIG.set(provider() if callable(provider) else None)
            try:
                return activity.page(owners_dir, limit=limit, after_cursor=after_cursor, priority_wake=priority_wake)
            finally:
                _DISCOVERY_CURATOR_CONFIG.reset(token)
        except Exception:
            # 投影不是权威；索引读写失败仍执行下方同一原扫描，不另造事实判据。
            _LOGGER.warning("owner activity projection unavailable", exc_info=True)
    page = discover_owner_home_page(
        owners_dir,
        limit=limit,
        after_cursor=after_cursor,
    )
    kinds = [(_owner_fact_kind(target.home_dir), target) for target in page.targets]
    hard = tuple(target.identity for kind, target in kinds if kind in ("hard", "settling"))
    soft = tuple(target.identity for kind, target in kinds if kind == "soft")
    return OwnerWakeDiscoveryPage(
        (*hard, *soft),
        page.next_cursor,
        page.scanned,
        hard_owners=hard,
        settling_owners=tuple(target.identity for kind, target in kinds if kind == "settling"),
        soft_owners=soft,
        soft_revisions=tuple(_soft_revision(target.home_dir) for kind, target in kinds if kind == "soft"),
    )


# LLM: 本地普通用户与provider共用同一有界可失效目录快照；分页仍按原排序键继续，不创建owner。
# LLM: Pagination reads one bounded, invalidatable directory snapshot instead of
# re-enumerating and re-sorting every owner home per page. The page contract is unchanged:
# the resume position still comes from bisect_right over the same sort key on the same
# sorted candidate order, so adding or removing an owner cannot make a page repeat or skip
# an owner that is still present. Do not add pagination state here — callers own cursors.
# 函数用途: 取一页 owner home(不判事实),网关的唤醒种入/owner 维护/orphan 三条路径各自
# 带游标翻页。改动时要同步 cli/gateway_loops.py 的三个调用点与
# tests/test_owner_wake_discovery.py 的分页/失效用例。
def discover_owner_home_page(
    owners_dir: str | Path,
    *,
    limit: int = 64,
    after_cursor: OwnerWakeCursor | None = None,
) -> OwnerHomeDiscoveryPage:
    """Return one bounded canonical provider-owner page without filtering facts.

    LLM: 候选按唯一身份去重并归一到规范 home;游标是身份键,所以同一个身份在
    旧位置与规范位置同时存在时也只出现一次,limit=1 连翻两页也不会跳过规范目标。
    """
    owners = Path(owners_dir)
    providers_root = owners / "providers"
    read = _OwnerDirectoryRead(owners)
    if read.status(providers_root) is None and read.status(owners / "local") is None:
        return OwnerHomeDiscoveryPage((), None, 0, incomplete=read.incomplete)
    canonical = str(step_real_path(owners_dir))
    with _ACTIVITY_BINDING_LOCK:
        activity = _ACTIVITY_BINDINGS.get(canonical)
    with _owner_home_snapshot(providers_root) as projection:
        read.projection = projection
        signature = _owner_home_quick_signature(providers_root, read)
        if activity is not None and activity._shared_sweep and os.name != "nt":
            # 排序表只存身份和路径。粗时间片过去后须重新取一次完整名单，此后目录没变就只翻页。
            # 每个返回项仍走下方逐级核对；中途换代的枚举保留原游标，结束后才接下一代。
            trusted = not read.incomplete and all(_directory_stamp_trusted(stamp) for stamp in (
                *signature[:3], *(stamp for _, stamp in signature[3])))
            signature = (signature, trusted)
            if (trusted and projection.ready and not projection.incomplete and projection.iterator is None
                    and signature == projection.signature):
                projection.next_scan = math.inf
        rows, cursor, _scanned = projection.page(
            signature=signature,
            stream=lambda: _canonical_owner_candidates(providers_root), cursor=after_cursor,
            limit=max(1, limit), scan_budget=128,
            rescan_seconds=activity.sweep_seconds if activity is not None else _SNAPSHOT_TTL_SECONDS,
        )
        # 旧排序页耗尽时，新一轮枚举可能还在分片。先交付已有身份，续查最后一个键之后的新增项。
        if cursor is None and projection.iterator is not None:
            cursor = tuple(rows[-1][:3]) if rows else after_cursor or ("", "", "")
        read.incomplete |= projection.incomplete
    targets = tuple(OwnerHomeDiscoveryTarget(_identity(provider, kind, identifier), Path(path))
                    for provider, kind, identifier, path in rows if read.status(Path(path)) is not None)
    return OwnerHomeDiscoveryPage(targets, cursor, len(rows), incomplete=read.incomplete)


def _owner_directory_status(owners: Path, directory: Path) -> os.stat_result | None:
    """提示和磁盘投影都只认规范树内的普通目录。临时 I/O 错误交回调用方退避。"""
    parts = directory.relative_to(owners).parts
    if ".." in parts:
        raise ValueError("owner directory must be beneath the owners root")
    current = owners
    try:
        # 固定层数，先检查 owners 本身；末段 lstat 不能排除父目录是链接。
        for part in ("", *parts):
            current /= part
            status = step_looks.entry(current)
            if status is None or not S_ISDIR(status.st_mode):
                return None
            if getattr(status, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:  # absent: 只有 Windows 的 stat 才带这个属性，别的系统没有重解析点
                return None
    except NotADirectoryError:  # absent: 上级不是文件夹，下面就不会有这个人的文件夹
        return None
    return status


@dataclass
class _OwnerDirectoryRead:
    """只在枚举时隔离局部 I/O 失败；优先提示仍区分不可读与已不存在。"""

    owners: Path
    incomplete: bool = False
    projection: OwnerDirectoryProjection | None = None

    def status(self, path: Path) -> os.stat_result | None:
        try:
            return _owner_directory_status(self.owners, path)
        except OSError:
            self.incomplete = True
            return None

    def buckets(self, providers_root: Path):
        root = self.status(providers_root)
        if root is None:
            return
        stamp = _directory_metadata(root)
        catalog = self.projection.provider_catalog if self.projection is not None else None
        trusted = _directory_stamp_trusted(stamp)
        if catalog is not None and catalog[0] == stamp and (not trusted or catalog[2]):
            providers = catalog[1]
        else:
            try:
                providers = sorted(providers_root.iterdir())
            except OSError:
                self.incomplete = True
                return
            if self.projection is not None:
                # 缓存目录名而不是授权；逐段核对和 bucket 代次仍然检查。
                self.projection.provider_catalog = (stamp, providers, trusted) if len(providers) <= 128 else None
        for provider in providers:
            if self.status(provider) is None:
                continue
            for bucket, kind in _PROVIDER_BUCKET_KINDS.items():
                # local 用户旧位置只诊断；local 群组仍是规范位置。
                if provider.name == _LEGACY_LOCAL_PROVIDER and bucket == _LEGACY_LOCAL_USER_BUCKET:
                    continue
                yield provider.name, kind, provider / bucket

    def entries(self, bucket: Path):
        if self.status(bucket) is None:
            return
        try:
            with os.scandir(bucket) as entries:
                for entry in entries:
                    try:
                        directory = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        self.incomplete = True
                        directory = False
                    # 不可读的条目也消耗原单页预算。
                    yield Path(entry.path) if directory else None
        except OSError:
            self.incomplete = True


@contextmanager
def _owner_home_snapshot(providers_root: Path):
    """只建立有界内存的临时排序投影；目录枚举由每次page的固定预算推进。"""
    key = str(providers_root)
    with _SNAPSHOT_LOCK:
        projection = _OWNER_HOME_SNAPSHOTS.get(key)
        if projection is None:
            projection = OwnerDirectoryProjection()
            _OWNER_HOME_SNAPSHOTS[key] = projection
        _OWNER_HOME_SNAPSHOTS.move_to_end(key)
        # 借用通过projection自己的锁与淘汰串行；缓存不拥有任何owner权限。
        while len(_OWNER_HOME_SNAPSHOTS) > _SNAPSHOT_MAX_ENTRY_COUNT:
            _, retired = _OWNER_HOME_SNAPSHOTS.popitem(last=False)
            retired.close()
        projection.lock.acquire()
    try:
        yield projection
    finally:
        projection.lock.release()


def _owner_home_quick_signature(providers_root: Path, read: _OwnerDirectoryRead | None = None) -> tuple[Any, ...]:
    """索引接线后，相邻页只核目录代次，不为每四个owner重复列整个bucket。

    元数据变化立即失效；粗粒度mtime风险仍由原快照TTL和扫描兜底限制。
    """
    read = read or _OwnerDirectoryRead(providers_root.parent)

    def signature(path):
        status = read.status(path)
        return _directory_metadata(status) if status is not None else (-1,)

    return (signature(providers_root), signature(providers_root.parent / "local"),
            signature(providers_root / "local" / "users"),
            tuple((str(bucket), signature(bucket))
                  for _provider, _kind, bucket in read.buckets(providers_root)))


# 函数用途: 只复用已完整发现的身份顺序。人员增删会改变所属桶，查库仍由各户的原入口准入。
def owner_home_list_stamp(owners: Path, *, starting: bool):
    providers = owners / "providers"
    read = _OwnerDirectoryRead(owners)
    with step_looks.one_step(), _owner_home_snapshot(providers) as projection:
        read.projection = projection
        signature = _owner_home_quick_signature(providers, read)
        # 已有排序页在新一代枚举期间仍能返回旧行，新人可能排在游标之前。该轮只用于推进，下一轮才可留存。
        if starting and projection.ready and (projection.iterator is not None
                                              or projection.signature not in (signature, (signature, True))):
            return None
        if (not read.incomplete and len(signature[3]) <= _WATCHED_PATH_MAX_COUNT
                and all(_directory_stamp_trusted(stamp) for stamp in (
                    *signature[:3], *(stamp for _, stamp in signature[3])))):
            return signature
    return None


def _quiet_topology(owners):
    """目录项增删只补读新身份；上级目录换代、共享的进程账本或读失败则不授票。"""
    providers = owners / "providers"
    read = _OwnerDirectoryRead(owners)
    # 一页前后各看一次才比得出页中间有没有变，不能沿用这一步里看过的。
    with step_looks.one_step(False), _owner_home_snapshot(providers) as projection:
        read.projection = projection
        signature = _owner_home_quick_signature(providers, read)
    if read.incomplete or len(signature[3]) > 256:
        return None
    buckets = [(owners / "local", signature[1]), *((Path(p), stamp) for p, stamp in signature[3])]
    for bucket, stamp in buckets:
        if stamp != (-1,):
            try:
                (bucket / ".my-agent-runtime").lstat()
            except FileNotFoundError:
                continue
            return None
    identities = tuple((str(path), stamp[:2]) for path, stamp in buckets)
    return identities, signature


# 函数用途: 本页开头就已放稳的目录才能跨轮复用。缺失项仍每页检查有无新建。
def _directory_stamp_trusted(stamp):
    return stamp == (-1,) or cache_entry_trustworthy(max(stamp[2:4]) + step_looks.looked_ago_ns())


def _directory_metadata(status) -> tuple[int, ...]:
    # ext4同一时钟tick内mtime/ctime可以完全相同；目录链接数覆盖子目录增删，尺寸覆盖可见结构变化。
    # 这仍是一次stat的失效提示，不能替代原有界重扫或授权事实。
    return (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_ctime_ns,
            status.st_size, status.st_nlink)


# LLM: The cursor is a sort key, never an index: resuming is "first key strictly greater than
# the last emitted key" over the same ordered key space, so owner insert/delete can only shift
# the boundary, never duplicate or skip an owner that is still present. keys and candidates
# must come from the same snapshot.
# 函数用途: 在已排序键上定位续页起点;after_cursor 为 None 表示从头开始。

def _identity_cursor(identity: Any) -> OwnerWakeCursor:
    return identity.provider, identity.owner_kind, identity.owner_id


# LLM: 身份键用于日志与诊断台账，形态与游标一致但面向人读；不参与任何权限判定。
# 函数用途: 生成可读的身份标识串。
def _owner_identity_key(identity: Any) -> str:
    return f"{identity.provider}/{identity.owner_kind}/{identity.owner_id}"


# LLM: 保留provider枚举原顺序，本地用户经过同一分页排序，main和链接不进入新候选。
# 函数用途: 合并两类规范owner目录作为原发现器的候选输入。
def _candidate_owner_homes(providers_root: Path):
    # 一条目录项就消耗一个扫描额度，包括无效文件和链接；不能先排序整个owner目录。
    owners = providers_root.parent
    read = _OwnerDirectoryRead(owners)
    for provider, kind, bucket in read.buckets(providers_root):
        for home in read.entries(bucket):
            yield (provider, kind, home) if home is not None else None
    for home in read.entries(owners / "local"):
        yield (("local", "user", home)
               if home is not None and home.name != "main" and not home.name.startswith(".") else None)
    # 历史位置只诊断，仍按目录项计量，绝不种入第二份owner。
    legacy = providers_root / _LEGACY_LOCAL_PROVIDER / _LEGACY_LOCAL_USER_BUCKET
    for home in read.entries(legacy):
        if home is not None:
            identity = _identity("local", "user", home.name)
            canonical = _canonical_owner_home(owners, identity)
            if canonical is not None:
                try:
                    present = _owner_directory_status(owners, canonical) is not None
                except OSError:
                    read.incomplete = True
                else:
                    report = _report_owner_home_conflict if present else _report_owner_home_legacy
                    report(identity, home, canonical)
        yield None
    if read.incomplete:
        yield OwnerDirectoryProjection.INCOMPLETE


def _canonical_owner_candidates(providers_root: Path):
    """流式归一化候选，身份去重与排序由临时SQLite主键完成。"""
    owners = providers_root.parent
    for candidate in _candidate_owner_homes(providers_root):
        if candidate is None or candidate is OwnerDirectoryProjection.INCOMPLETE:
            yield candidate
            continue
        provider, kind, home = candidate
        identity = _identity(provider, kind, home.name)
        canonical = _canonical_owner_home(owners, identity)
        if canonical is None:
            yield None
            continue
        try:
            if canonical != home and _owner_directory_status(owners, canonical.parent) is not None:
                if canonical.is_symlink():
                    yield None
                    continue
                if _owner_directory_status(owners, canonical) is not None:
                    home = canonical
        except OSError:
            yield OwnerDirectoryProjection.INCOMPLETE
            continue
        yield (*_identity_cursor(identity), str(home))


def _canonical_owner_home(owners: Path, identity: Any) -> Path | None:
    from .user_space.owner_resolver import _owner_home_in

    try:
        return _owner_home_in(owners, identity)
    except ValueError:
        return None


# LLM: 每进程每个身份只报一次，避免周期扫描反复刷屏；诊断只描述位置事实。
# 函数用途: 报告「某身份只存在于历史遗留位置」的结构化诊断。
def _report_owner_home_legacy(identity: Any, legacy_home: Path, canonical_home: Path) -> None:
    key = _owner_identity_key(identity)
    if not _OwnerHomeDiagnosticLedger.claim(f"legacy:{key}"):
        return
    _LOGGER.warning(
        "OWNER_HOME_LEGACY_LOCATION identity=%s legacy_home=%s canonical_home=%s",
        key,
        legacy_home,
        canonical_home,
        extra={
            "owner_home_diagnostic": {
                "code": "OWNER_HOME_LEGACY_LOCATION",
                "identity": key,
                "legacy_home": str(legacy_home),
                "canonical_home": str(canonical_home),
            }
        },
    )


# LLM: 新旧并存时以规范位置为准；诊断只报告冲突，不删除旧目录、不改写身份归属。
# 函数用途: 报告「同一身份同时存在旧位置与规范位置」的结构化诊断。
def _report_owner_home_conflict(identity: Any, legacy_home: Path, canonical_home: Path) -> None:
    key = _owner_identity_key(identity)
    if not _OwnerHomeDiagnosticLedger.claim(f"conflict:{key}"):
        return
    _LOGGER.warning(
        "OWNER_HOME_LOCATION_CONFLICT identity=%s legacy_home=%s canonical_home=%s",
        key,
        legacy_home,
        canonical_home,
        extra={
            "owner_home_diagnostic": {
                "code": "OWNER_HOME_LOCATION_CONFLICT",
                "identity": key,
                "legacy_home": str(legacy_home),
                "canonical_home": str(canonical_home),
            }
        },
    )


def seed_registry_from_disk(registry: Any, owners_dir: str | Path, *, limit: int = 64) -> int:
    """把磁盘发现的待唤醒 owner 种进活跃登记表;返回种入数。best-effort,绝不外抛。"""
    return seed_registry_page_from_disk(registry, owners_dir, limit=limit).seeded


# LLM: 硬事实 owner 先种(registry 满时优先逐软、软 owner 被拒时硬仍然入表),软事实(curator)后种；只写内存登记表。
# 函数用途: 把一页发现结果按硬先软后写入登记表，返回新种入数。
def record_discovery_page(registry: Any, page: OwnerWakeDiscoveryPage) -> int:
    seeded = 0
    record_settlement = getattr(registry, "record_settlement", None)
    settling = {_identity_cursor(owner) for owner in getattr(page, "settling_owners", ())}
    for owner in page.hard_owners:
        if settling and callable(record_settlement) and _identity_cursor(owner) in settling:
            seeded += int(record_settlement(owner))
        elif registry.record(owner, hard=True):
            seeded += 1
    record_soft = getattr(registry, "record_discovered_soft", None)
    revisions = getattr(page, "soft_revisions", ())
    for index, owner in enumerate(page.soft_owners):
        if callable(record_soft) and index < len(revisions):
            seeded += int(record_soft(owner, revisions[index]))
        elif registry.record(owner, hard=False):
            seeded += 1
    return seeded


def seed_registry_page_from_disk(
    registry: Any,
    owners_dir: str | Path,
    *,
    limit: int = 64,
    after_cursor: OwnerWakeCursor | None = None,
) -> OwnerWakeSeedPage:
    """Seed one bounded page and return its continuation cursor.

    硬事实 owner 先种(registry 满时优先逐软、软 owner 被拒时硬仍然入表),
    软事实(curator)后种——软活可以等,硬活不能饿死。"""
    try:
        page = discover_wake_pending_owner_page(
            owners_dir,
            limit=limit,
            after_cursor=after_cursor,
        )
        return OwnerWakeSeedPage(record_discovery_page(registry, page), page.next_cursor, page.scanned)
    except Exception:
        _LOGGER.warning("owner wake discovery failed (owners_dir=%s)", owners_dir, exc_info=True)
        return OwnerWakeSeedPage(0, after_cursor, 0)


# 事实类别:hard = 必须被驱动(等不起),soft = 可以等(池满时被逐出/拒绝)。
# 真机实锤分层必要性:215 个 feishu 测试号的 curator 软活把 64 容量登记表/池灌满,
# 真活 user-a 的 wake 硬事实按字母序最后被 LRU 逐出 → 唤醒永不消费 → 父任务永不收口。
#
# LLM: This is the only entry point the page path uses. A cached verdict is reused only when the
# freshly recomputed structural signature matches AND the deadline derived at evaluation time has
# not passed. Every failure path (unreadable signature, cache miss, changed signature) falls back
# to the live evaluation below, which stays the single implementation of the fact rules.
#
# Caching is adaptive: the signature itself costs directory metadata walks, so for an owner whose
# evaluation is already cheap (empty/quiet home, or a fact found by the first predicate) paying for
# the signature would cost more than the judgement it replaces. Only judgements slower than
# _FACT_MIN_CACHED_SECONDS are remembered, which removes the regression for light owners while
# keeping the win for content-heavy ones.
# LLM: 只缓存同一快照内稳定判断；分页probe发现hard后，本次二次判定不得覆盖成否定并长时缓存。
# 函数用途: 判定一个 owner home 是否有待驱动的事实;贵的判定在文件没变时不再逐盘重读。
def _owner_fact_kind(owner_home: Path) -> str:
    tick = _WAKE_REPAIR_TICK.set(False)
    paged = _FACTS_UNSETTLED.set(False)
    err_token = _DISCOVERY_DB_ERROR_HANDLER.set(
        lambda exc: _report_owner_wake_runtime_db_unreadable(owner_home, exc)
    )
    kind: str | None = None
    try:
        with kept_files.readonly_probe_scope(owner_home, scope="user"):
            # 发现页自己收集有效期，不再进另一套会逐文件签名、重复判定的缓存。
            # 独立调用看见旧账本也必须走它自己的续点和正事实复核。
            validity = _FACTS_VALID_UNTIL.get()
            if validity is not None or _has_task_discovery_sources(owner_home):
                deadlines = []
                review = validity if validity is not None and owner_home == validity.home else None
                previous = review.previous if review else None
                current = review.current if review else None
                if (previous and previous.watched and isinstance(current, _OwnerProof)
                        and current != previous.stamp and current.shared == previous.stamp.shared
                        and time.time() < previous.until):
                    deadlines.append(previous.until)
                    kind = _changed_owner_facts(owner_home, deadlines, previous, current)
                    review.selective = True
                else:
                    kind = _evaluate_owner_fact_kind(owner_home, deadlines)
                if review is not None and kind in ("none", "soft") and not _FACTS_UNSETTLED.get():
                    review.until = min(deadlines, default=math.inf)
            else:
                kind = _owner_fact_kind_cached(owner_home)
        return kind
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
        if kind in ("hard", "settling"):
            return kind
        _report_owner_wake_runtime_db_unreadable(owner_home, exc)
        return "unknown"
    finally:
        _DISCOVERY_DB_ERROR_HANDLER.reset(err_token)
        _FACTS_UNSETTLED.reset(paged)
        _WAKE_REPAIR_TICK.reset(tick)


def _owner_fact_kind_cached(owner_home: Path) -> str:
    cache_key = str(owner_home)
    cached = _cached_owner_fact_kind(cache_key)
    if cached is not None and time.monotonic() < cached.valid_until:
        try:
            digest, _files = _owner_fact_signature_digest(owner_home)
        except Exception:  # noqa: BLE001 签名不可读: 不缓存,直接现读
            _bump_fact_stat("fallback")
            return _evaluate_owner_fact_kind(owner_home, [])
        if cached.signature_digest == digest:
            _bump_fact_stat("hit")
            return cached.kind
        # 签名变了: 落到现读(下面的 miss 统计由 _store/_drop 路径统一负责)
    # 未命中分两步,顺序很关键:
    #   ① **先判定、后决定要不要签名**。判定比"为它维护签名"便宜(安静 owner)时就直接返回,
    #      一个字节的签名成本都不付——这正是 _FACT_MIN_CACHED_SECONDS 要保护的人群(实测:先取
    #      签名再判定会让这类 owner 每调用慢 2.5x)。
    #   ② 只有判定确实贵、值得缓存时,才做快照绑定: 判定前取一次签名 → 再判定一次 → 判定后
    #      再取一次签名,两次一致才允许写缓存。旧实现是"判定(旧状态)→ 签名(新状态)"直接写缓存,
    #      会留下从未同时成立的 (kind, digest) 组合,后续按摘要命中它,最长 _FACT_TTL_SECONDS
    #      看不到新 wake。不一致时用新快照**有界**重判一次(最多一次,不是无界重试),仍不一致就
    #      只返回结论、不写缓存(下次调用照旧现读)。
    kind, elapsed = _probe_owner_fact_kind(owner_home)
    if _FACTS_UNSETTLED.get() or kind == "unknown" or elapsed < _FACT_MIN_CACHED_SECONDS:
        _drop_owner_fact_kind(cache_key)
        _bump_fact_stat("cheap")
        return kind
    for attempt in (0, 1):
        deadlines: list[float] = []
        before = _owner_fact_signature_or_none(owner_home)
        if before is None:
            _bump_fact_stat("fallback")
            return kind
        rechecked = _evaluate_owner_fact_kind(owner_home, deadlines)
        if kind in ("hard", "settling") and rechecked not in ("hard", "settling"):
            _drop_owner_fact_kind(cache_key)
            return kind
        kind = rechecked
        if _FACTS_UNSETTLED.get() or kind == "unknown":
            _drop_owner_fact_kind(cache_key)
            return kind
        try:
            digest, file_count = _owner_fact_signature_digest(owner_home)
        except Exception:  # noqa: BLE001 签名不可读: 结论照常返回,只是不缓存
            _bump_fact_stat("fallback")
            return kind
        if digest == before:
            # 时间边界用墙钟(time.time,与各谓词同域)表达,再折算成 monotonic 有效期(不受改钟影响)。
            budget = _FACT_TTL_SECONDS
            if deadlines:
                budget = min(budget, max(0.0, min(deadlines) - time.time()))
            _store_owner_fact_kind(
                cache_key,
                _OwnerFactCacheEntry(
                    signature_digest=digest,
                    valid_until=time.monotonic() + budget,
                    kind=kind,
                    files=file_count,
                ),
            )
            _bump_fact_stat("miss")
            return kind
        _drop_owner_fact_kind(cache_key)
        if attempt == 0:
            _bump_fact_stat("racing")
            continue
    # 连续两次判定都撞上改写: 只返回最后一次结论,不缓存(宁可下次现读,也不写错绑定)。
    _bump_fact_stat("unstable")
    return kind


# 函数用途: 现读判定一次并返回 (结论, 判定耗时秒);只用于判断"值不值得为它维护签名"。
def _probe_owner_fact_kind(owner_home: Path) -> tuple[str, float]:
    started = time.perf_counter()
    kind = _evaluate_owner_fact_kind(owner_home, [])
    return kind, time.perf_counter() - started


# 函数用途: 取 owner home 的结构签名摘要;读不到签名时返回 None,由调用方决定是否还能缓存。
def _owner_fact_signature_or_none(owner_home: Path, sign=None) -> str | _OwnerProof | None:
    try:
        digest, _files = (sign or _owner_fact_signature_digest)(owner_home)
    except Exception:  # noqa: BLE001 签名不可读: 调用方按"不能绑定快照"处理
        return None
    return digest


def _changed_owner_facts(home, deadlines, previous, current):
    """仅在共有来源一致且原结论未过期时使用。保留旧截止，最晚按原时间完整复核。"""
    from .conversation.process_events import owner_has_pending_process_completions

    old = previous.stamp
    if current.process != old.process and owner_has_pending_process_completions(home):
        return "hard"
    if current.scheduler != old.scheduler:
        scheduler = _has_due_scheduler_fact(home, deadline_out=deadlines, classify_settlement=True)
        if scheduler:
            return "settling" if scheduler == "settling" else "hard"
    if current.curator != old.curator:
        return "soft" if _owner_has_soft_facts(home, deadline_out=deadlines) else "none"
    return previous.kind


def _evaluate_owner_fact_kind(owner_home: Path, deadlines: list[float]) -> str:
    """现读判定(唯一实现): 硬事实优先,其次软事实,都没有就是 none。

    ``deadlines`` 收集"本次结论可能因时间而改变"的最早墙钟时刻(policy/job 到点、
    策展 interval/退避/日终、执行权锁重探);调用方用它决定缓存有效期,传空列表即
    "只按文件事实失效"。
    """
    hard = _owner_has_hard_facts(owner_home, deadline_out=deadlines)
    if hard:
        return "settling" if hard == "settling" else "hard"
    if hard is None:
        _FACTS_UNSETTLED.set(True)  # 硬事实没核完时，软结论也只够这一轮用。
    if _owner_has_soft_facts(owner_home, deadline_out=deadlines):
        return "soft"
    return "unknown" if hard is None else "none"


def _cached_owner_fact_kind(cache_key: str) -> _OwnerFactCacheEntry | None:
    """读事实缓存条目(只读快照;命中确认后再 move_to_end)。"""
    with _OWNER_FACT_LOCK:
        return _OWNER_FACT_CACHE.get(cache_key)


def _drop_owner_fact_kind(cache_key: str) -> None:
    """丢弃事实缓存条目(判定变便宜/签名变化/判定异常时的保守处理)。"""
    with _OWNER_FACT_LOCK:
        _OWNER_FACT_CACHE.pop(cache_key, None)


def _store_owner_fact_kind(cache_key: str, entry: _OwnerFactCacheEntry) -> None:
    """写入有界事实缓存(条目数上界,超出按 LRU 淘汰)。"""
    with _OWNER_FACT_LOCK:
        _OWNER_FACT_CACHE[cache_key] = entry
        _OWNER_FACT_CACHE.move_to_end(cache_key)
        while len(_OWNER_FACT_CACHE) > _FACT_MAX_ENTRY_COUNT:
            _OWNER_FACT_CACHE.popitem(last=False)


def _bump_fact_stat(name: str) -> None:
    """事实缓存结构化计数(命中/未命中/回退现读);缺键容忍,计数不影响主链路。"""
    with _OWNER_FACT_LOCK:
        _OWNER_FACT_STATS[name] = int(_OWNER_FACT_STATS.get(name, 0)) + 1


# LLM: agents签名采用独立有界页，选路JSON与目标元数据一同失效；两处runtime及WAL均覆盖，不用全量glob换命中。
# LLM: The signature must cover exactly the paths the fact predicates read; a path that is read
# but not signed can change without invalidating the cached verdict. When a predicate starts
# reading a new path, add it here in the same change (tests assert add/remove/edit invalidation).
# Outside the bounded agents page only metadata is read. The page parses the same workspace
# selector inputs as orphan filtering, never SQLite rows or workspace contents.
# 函数用途: 计算 owner home 事实相关文件的结构化签名,供判定缓存失效比较。
def _wake_planning_rev_for_root(root: Path) -> int:
    from .conversation.store_wakes import planning_dir_revision

    return planning_dir_revision(root / "wake_queue")


def _disk_only_wake_dir_signature(directory: Path) -> tuple[Any, ...]:
    try:
        info = step_looks.entry_if_there(directory)
    except OSError:
        return (("scan_error",),)
    if info is None:
        return ()
    if not S_ISDIR(info.st_mode):
        return (("non_dir", int(info.st_mode)),)
    return _dir_entries_signature(directory, "*.json")


def _owner_fact_signature(owner_home: Path) -> tuple[tuple[str, tuple[Any, ...]], ...]:
    from .tooling.process_session_store import process_session_store_root

    parts: list[tuple[str, tuple[Any, ...]]] = []
    parts.append(("process_completions", _dir_entries_signature(process_session_store_root(owner_home, owner_home), "bg-*.json")))
    store_roots = tuple(_store_roots(owner_home, probe_db=False))
    parts.append(("store_roots", tuple(str(root) for root in store_roots)))
    for root in store_roots:
        plan_rev = _wake_planning_rev_for_root(root)
        parts.append((f"wake_urgent:{root}", (plan_rev, *_disk_only_wake_dir_signature(root / "wake_queue" / "urgent"))))
        parts.append((f"wake_normal:{root}", (plan_rev, *_disk_only_wake_dir_signature(root / "wake_queue" / "normal"))))
        parts.append((f"wake_attempts:{root}", _dir_own_signature(root / "wake_queue" / "attempts")))
        parts.append((f"policies:{root}", _dir_entries_signature(root / "progress_policies", "*.json")))
        parts.append((f"messages:{root}", _dir_entries_signature(root / "messages", "*.jsonl")))
    parts.append(("agents", _pending_subagent_signature(owner_home)))
    # 启用旧账本时发现层读取自己的有界游标，因此聚合摘要只签起始代次。
    parts.append(("task_links", _dir_own_signature(owner_home.joinpath(*_TASK_DISCOVERY_WORKSPACE))))
    for label in ("tasks", "runs"):
        parts.append((f"ledger:{label}", _dir_own_signature(owner_home / label)))
    parts.append(("audit", _dir_entries_signature(owner_home / "audit", "*.jsonl")))
    for relative in (
        "memory_policy.json",
        "memory/curator/state.json",
        "memory/candidates.jsonl",
        "memory/long_term/memory.jsonl.manifest.json",
        "memory/long_term/memory_read_index.sqlite3",
        "data/scheduler/store.json",
    ):
        parts.append((relative, _file_signature(owner_home / relative)))
    if (owner_home / "memory/curator/state.json").is_file():
        parts.append(("curator_inputs", (_soft_revision(owner_home),)))
    # runtime.db 走 WAL:只 stat 主库会漏掉"提交只写了 -wal"的变化,三个文件一起签。
    db_path = runtime_db_path(owner_home)
    for suffix in ("", "-wal", "-shm"):
        parts.append((f"runtime_db{suffix}", _file_signature(Path(f"{db_path}{suffix}"))))
    for suffix in ("", "-wal", "-shm"):
        parts.append((f"data_runtime_db{suffix}", _file_signature(Path(f"{owner_home / 'data/runtime.db'}{suffix}"))))
    return tuple(parts)


# 完整探测直接读的单个文件：判据读源在前，登记维护期限的读源在后。
_PROOF_FILE_NAMES = (
    "memory_policy.json", "memory/curator/state.json", "memory/candidates.jsonl",
    "memory/long_term/memory.jsonl.manifest.json", "memory/long_term/memory_read_index.sqlite3",
    "data/scheduler/store.json", "runtime.db", "data/runtime.db",
    "data/maintenance.json", "data/retired_business/v1/receipt.json", "retention.json", "quota.json",
    ".owner-quota-ledger.json", "owner_state.sqlite3",
    "data/local_store.sqlite3", "data/local_store/local.db", "local_store/local.db",
)


# LLM: 与 _owner_fact_signature 是同一批判据读源（另加维护期限），谓词新增读源时两处一起改。每个文件都含 ctime，
#   原位恢复旧内容也算新代次；消息只取两个目录的代次（同 curator_dispatch.dispatch_stamp：追加时原子重发线程记录），
#   不逐个核对历史消息。已入库的记录不另问库：提交必改 runtime.db 或它的 -wal。记录过多或一片时间内走不完就没有签名，
#   该户照旧完整探测。这里新增读源时必须同时交给 sources，下一轮就靠它们判断签名变没变。
# 函数用途: 计算安静依据的签名；读不出或走不完时抛错，由调用方按没有依据处理。
def _owner_proof_digest(owner_home: Path, sources: _ProofSources | None = None) -> tuple[_OwnerProof, int]:
    from .tooling.process_session_store import process_session_store_root

    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    if sources is None:
        sources = _ProofSources()
    else:
        sources.see_layout(owner_home)
    see = sources.see
    files = {name: _home_file_stamp(owner_home, name, see) for name in _PROOF_FILE_NAMES}
    process = _entries_stamp(process_session_store_root(owner_home, owner_home), "bg-", deadline, sources)
    scheduler = files.pop("data/scheduler/store.json")
    curator = [
        _curator_settings_revision(),
        _entries_stamp(owner_home / "audit", "", deadline, sources),
        _dir_own_signature(see(owner_home / "compact" / "archive")),
        *(files.pop(name) for name in _PROOF_FILE_NAMES if name.startswith(("memory/", "memory_policy."))),
    ]
    parts = [
        _pending_subagent_signature(owner_home, sources),
        *(files.pop(name) for name in ("runtime.db", "data/runtime.db", "owner_state.sqlite3")),
        *(_home_file_stamp(owner_home, f"{name}-wal", see) for name in ("runtime.db", "data/runtime.db", "owner_state.sqlite3")),
    ]
    # 两个入口都没有时，后来新建任意一个都会启用任务核对。已启用时看关联目录，
    # 活关联未核销就不签收；任务日期分桶里的历史增删不影响已核销的结论。
    if not _has_task_discovery_sources(owner_home):
        parts.append(tuple(_dir_own_signature(see(owner_home / name)) for name in ("tasks", "runs")))
    for root in _store_roots(owner_home, probe_db=False):
        sources.roots.append(root)
        urgent, normal = (_disk_only_wake_dir_signature(see(root / "wake_queue" / name)) for name in ("urgent", "normal"))
        # 库外还留着唤醒记录的户逐份核对，照旧每轮重算签名。
        sources.whole &= all(not signature or signature[2:3] == (0,) for signature in (urgent, normal))
        parts.append((str(root), _dir_own_signature(see(root / "messages")), _dir_own_signature(see(root / "threads")),
                      _wake_planning_rev_for_root(root), urgent, normal,
                      *(_entries_stamp(root / name, "", deadline, sources) for name in (
                          "wake_queue/attempts", "progress_policies")),
                      _task_entries_stamp(owner_home, root / "tasks", deadline, sources)))
    if step_looks.kind(owner_home / "memory/curator/state.json") is not None:
        curator.append(_soft_revision(owner_home))
    return _OwnerProof(_stamps_digest(parts), _stamps_digest(scheduler), _stamps_digest(process),
                       _stamps_digest(curator), _stamps_digest(files.items())), len(parts)


def _curator_settings_revision() -> str:
    config = _DISCOVERY_CURATOR_CONFIG.get()
    return step_looks.once(("curator settings", id(config)), config.revision) if config is not None else ""


class _ProofSources:
    """算一次签名时问过的全部路径。"""

    def __init__(self):
        self.paths: dict[str, None] = {}
        self.roots: list[Path] = []
        self.whole = True  # 有一处读源不能只凭路径的代次判断时为假

    def see(self, path):
        self.paths[os.fspath(path)] = None
        return path

    # 函数用途: 会话库可能在的位置：新开的工作区、工作区里新开的会话库都要看得到。
    def see_layout(self, owner_home: Path) -> None:
        workspaces = self.see(owner_home / "workspace/runtime/workspaces")
        for store in (owner_home, owner_home / "data", *(workspaces / name for name in step_looks.names(workspaces))):
            self.see(store / "conversations")


# LLM: 名字的增删必改所在文件夹的时间，所以文件夹只看它自己，不再列。空的 -wal 随连接开合来去，只看它是不是还空着。
# 函数用途: 一个路径此刻的代次，不在时为空；同一步里只问系统一次。
def _watched_stamp(path: str) -> tuple[int, ...]:
    info = step_looks.entry(path)
    if info is None:
        return ()
    if path.endswith("-wal"):
        return cache_stat_signature(info)[:4] if info.st_size else (0,)
    return cache_stat_signature(info)


# LLM: 本人文件夹里不在的路径由最近一层还在的文件夹代看，几个不在的合成一眼。文件夹外面的上级是大家共用的，
#   别人的增减也会动它，所以记的是“这个名字还不在”。
# 函数用途: 代表这个路径去看的路径，和它此刻的代次。
def _nearest_watched(path: str, home: str) -> tuple[str, tuple[int, ...]]:
    stamp = _watched_stamp(path) if step_looks.entry_if_there(path) is not None else ()
    while not stamp:
        above = os.path.dirname(path)
        stamp = _watched_stamp(above) if step_looks.entry_if_there(above) is not None else ()
        if stamp and not f"{above}{os.sep}".startswith(home):
            return path, ()
        path = above
    return path, stamp


# LLM: started 是算签名之前的时刻。只收那时已经放稳的代次（见 cache_freshness）：算签名的途中、同一时间刻度里的改动都晚于它，
#   所以这里再看一遍得到的代次就是签名所依据的那些。链接不收，目标换了看不出来。
#   主文件夹的时间随数据库旁件开合变动，所以直接落在它里面的缺名另记，代次变了再逐个看名字。
# 函数用途: 把签名问过的路径收成下一轮逐个看的单子；说不准时返回 None，照旧每轮重算签名。
def _watch_sources(owner_home: Path, sources: _ProofSources, started: int, *, soft: bool) -> _WatchedSources | None:
    if not sources.whole or len(sources.paths) > _WATCHED_PATH_MAX_COUNT:
        return None
    home, settled = f"{owner_home}{os.sep}", started - int(CACHE_TRUST_AGE_SECONDS * 1_000_000_000)
    stamps: dict[str, tuple[int, ...]] = {}
    absent: dict[str, None] = {}
    try:
        folder = _settled_folder_stamp(owner_home, settled)
        if soft or (owner_home / "memory/curator/state.json").is_file():
            for path in curator_model_sources(owner_home):
                sources.see(path)
        for name in sources.paths:
            path, stamp = _nearest_watched(name, home)
            if stamp and f"{path}{os.sep}" == home:
                absent[sys.intern(name.removeprefix(home))] = None
                continue
            if stamp and S_ISLNK(step_looks.entry(path).st_mode) or max(stamp[3:], default=0) > settled:
                return None
            stamps[path.removeprefix(home)] = stamp
    except (OSError, ValueError):  # keep: 有一处看不了、认不出就不收这份单子，签名那一侧照旧判断
        return None
    roots = tuple(sources.roots)
    return _WatchedSources(tuple(map(sys.intern, stamps)), _stamps_digest(stamps.values()), roots, _memory_revisions(roots),
                           _soft_revision(owner_home) if soft else "", tuple(absent), folder)


# 函数用途: 主文件夹此刻的代次；还没放稳时为空，下一次照样逐个看名字。
def _settled_folder_stamp(owner_home: Path, settled: int) -> tuple[int, ...]:
    stamp = _watched_stamp(os.fspath(owner_home))
    return stamp if max(stamp[3:], default=0) <= settled else ()


def _stamps_digest(stamps) -> bytes:
    return hashlib.blake2b(repr(list(stamps)).encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _memory_revisions(roots) -> tuple:
    return _curator_settings_revision(), *(_wake_planning_rev_for_root(root) for root in roots)


# LLM: 先取主文件夹的代次再看名字：看完之后的增减会让下一次的代次对不上。数据库旁件开合只动文件夹的时间，不动任何读源。
# 函数用途: 单子仍成立就返回它，主文件夹换过代次时带上新的；有变化或看不了时返回 None，由重算签名的一侧处理。
def _sources_unchanged(owner_home: Path, watched: _WatchedSources) -> _WatchedSources | None:
    if watched.revisions != _memory_revisions(watched.roots):
        return None
    try:
        proof = watched.subscription
        if proof is None or not proof.valid:
            proof = watched
        elif proof.root != _watched_stamp(os.fspath(owner_home))[:2]:
            return None
        if proof.stamp != _stamps_digest(_watched_stamp(os.path.join(owner_home, path)) for path in proof.paths):
            return None
        if not watched.absent:
            return watched
        settled = time.time_ns() - step_looks.looked_ago_ns() - int(CACHE_TRUST_AGE_SECONDS * 1_000_000_000)
        folder = _settled_folder_stamp(owner_home, settled)
        if folder and folder == watched.folder:
            return watched
        if any(step_looks.entry(os.path.join(owner_home, name)) is not None for name in watched.absent):
            return None
    except OSError:  # keep: 看不了就说不准，重算签名；它也读不出时该户照旧完整探测
        return None
    return watched if folder == watched.folder else replace(watched, folder=folder)


def _file_stamp(path: str) -> tuple[int, ...]:
    try:
        info = step_looks.entry(path)
        if info is not None and S_ISLNK(info.st_mode):
            info = os.stat(path)
        return cache_stat_signature(info) if info is not None else ()
    # absent: 没有这个文件也是可比的状态，它出现或消失都会让签名对不上。
    except FileNotFoundError:
        return ()


# 函数用途: 主文件夹底下一个固定文件的代次；从上往下看，哪一级文件夹没有就到那里为止。
def _home_file_stamp(owner_home: Path, name: str, see: Callable[[str], str]) -> tuple[int, ...]:
    path = see(f"{owner_home}/{name}")
    folder = os.fspath(owner_home)
    for part in name.split("/")[:-1]:
        folder = f"{folder}/{part}"
        if step_looks.entry_if_there(folder) is None:
            return ()
    if step_looks.entry_if_there(path) is None:
        return ()
    return _wal_stamp(path) if name.endswith("-wal") else _file_stamp(path)


def _wal_stamp(path: str) -> tuple[int, ...]:
    """有内容的 -wal 才可能带着还没并回主库的提交；空文件随连接开合来去，和没有一样。"""
    stamp = _file_stamp(path)
    # 不看 ctime：以 root 运行时 SQLite 每次打开都重设属主，只读也会改它；提交必改大小或写时间。
    return stamp[:4] if stamp and stamp[2] else ()


def _entries_stamp(directory: Path, prefix: str, deadline: float, sources: _ProofSources) -> tuple:
    """目录自身和其中各记录文件的代次；锁、临时文件和未装完的提交日志只体现在目录代次里。"""
    stamps = [_dir_own_signature(sources.see(directory))]
    names = step_looks.names(directory, limit=_PROOF_DIRECTORY_MAX_COUNT)
    if len(names) > _PROOF_DIRECTORY_MAX_COUNT:
        raise BlockingIOError("owner proof directory exceeds one look")
    for name in names:
        if name.startswith(prefix) and name.endswith((".json", ".jsonl")):
            check_io_deadline(deadline)
            stamps.append((name, _file_stamp(sources.see(f"{directory}/{name}"))))
    return tuple(stamps)


def _owner_fact_signature_digest(owner_home: Path) -> tuple[str, int]:
    """把结构化签名折叠成定长摘要 + 文件计数(缓存条目因此有界,键仍来自磁盘事实)。"""
    parts = _owner_fact_signature(owner_home)
    files = sum(len(payload) for _name, payload in parts)
    blob = repr(parts).encode("utf-8", "surrogatepass")
    return hashlib.blake2b(blob, digest_size=16).hexdigest(), files


# LLM: 小目录逐项现读；大目录签名复用有界投影，活跃项即刻检测，历史项定期复核。
# 函数用途: 为事实缓存提供目录签名，不在每轮重新遍历历史状态。
def _dir_entries_signature(root: Path, pattern: str) -> tuple[Any, ...]:
    try:
        return _directory_scan(root, "flat", pattern).signature
    except OSError:
        return (("scan_error",),)


def _dir_own_signature(root: Path) -> tuple[int, ...]:
    """目录结构指纹包含链接数，避免粗粒度时钟下新增用户等到TTL才发现。已入库的记录由同一份签名里的 runtime.db 和 -wal 代表。"""
    try:
        info = step_looks.entry_if_there(root)
        if info is not None and S_ISLNK(info.st_mode):
            info = root.stat()
        return (-1,) if info is None else _directory_metadata(info)
    except OSError:
        return (-1,)


class OwnerRetirementState(Enum):
    RECHECK = "recheck"
    PRESENT = "present"
    SETTLED = "settled"
    UNKNOWN = "unknown"


class _RetirementSlice(BlockingIOError):
    """本片预算已用完，仍可保存已核验的前缀。"""


@dataclass
class _RetirementRead:
    deadline: float
    entries: int = STORAGE_LANE_SLICE_ENTRIES
    bytes_left: int = STORAGE_LANE_SLICE_BYTES
    stamps: dict = field(default_factory=dict)
    future_due: float = math.inf
    home: Path | None = None
    current_store: Path | None = None
    proof: dict = field(default_factory=dict)
    witnesses: dict = field(default_factory=dict)
    incomplete: bool = False

    def location(self, path):
        if self.home is not None and path.is_relative_to(self.home):
            return "home:", self.home, path.relative_to(self.home)
        if self.current_store is not None and path.is_relative_to(self.current_store):
            return "store:", self.current_store, path.relative_to(self.current_store)
        return None

    def witness_path(self, key):
        scope, relative = key.split(":", 1)
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid owner retirement witness path")
        root = self.home if scope == "home" else self.current_store if scope == "store" else None
        if root is None:
            raise ValueError("invalid owner retirement witness scope")
        return root / path

    def stamp(self, path, *, directory=False, witness=False):
        check_io_deadline(self.deadline)
        key = (path, directory)
        stamp = _retirement_source_stamp(path, directory=directory)
        if self.stamps.setdefault(key, stamp) != stamp:
            raise BlockingIOError("owner retirement source generation changed")
        if path != self.home and (directory or witness):
            location = self.location(path)
            if location is not None:
                scope, _, relative = location
                observed = [directory, list(stamp) if stamp is not None else None]
                if self.witnesses.setdefault(scope + relative.as_posix(), observed) != observed:
                    raise BlockingIOError("owner retirement witness generation changed")
        return stamp

    @contextmanager
    def locator_probe(self, home):
        from .user_space.home_indexes import task_ref_lookup_scope

        if self.stamp(home / "cache" / "task_locator.sqlite3") is None:
            yield None, None
            return
        scope = task_ref_lookup_scope(home)
        with _quiescent_probe_connection(home, deadline=self.deadline, database=scope.projection) as conn:
            if conn is not None:
                conn.execute("BEGIN")
            yield conn, scope.owner_id

    def verify(self):
        for path, directory in tuple(self.stamps):
            self.stamp(path, directory=directory)
        if self.home is not None:
            for key, (directory, previous) in self.witnesses.items():
                check_io_deadline(self.deadline)
                path = self.witness_path(key)
                if (path, directory) in self.stamps:
                    continue
                stamp = _retirement_source_stamp(path, directory=directory)
                if previous != (list(stamp) if stamp is not None else None):
                    raise BlockingIOError("owner retirement witness generation changed")
        if time.time() >= self.future_due:
            raise BlockingIOError("owner retirement deadline became due")
        check_io_deadline(self.deadline)

    def names(self, directory, *, checked_page=None):
        """仅在观察到 EOF 且前缀已经核验后允许证明目录安静。"""
        before = self.stamp(directory, directory=True)
        if before is None:
            return
        location = self.location(directory)
        if location is None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if self.entries == 0:
                        raise BlockingIOError("owner retirement entry budget exhausted")
                    self.entries -= 1
                    check_io_deadline(self.deadline)
                    yield entry.name
            self.stamp(directory, directory=True)
            return

        scope, root, relative = location
        parts = relative.parts
        key = scope + relative.as_posix()
        page = self.proof.get(key, {})
        while not page.get("eof") or page.get("pending"):
            if self.entries == 0 or time.monotonic() + 0.005 >= self.deadline:
                raise _RetirementSlice("owner retirement directory has more entries")
            current = _directory_cursor_next(root, parts, page, self.entries)
            self.stamp(directory, directory=True)
            pending = current["pending"]
            if current is not page:
                self.entries -= max(0, current["cursor"].get("last_scanned", 0) - len(pending))
            previous, page = page, current
            visited = 0
            try:
                for name in pending:
                    if self.entries == 0 or time.monotonic() + 0.005 >= self.deadline:
                        raise _RetirementSlice("owner retirement directory has more entries")
                    self.entries -= 1
                    yield name
                    visited += 1
            finally:
                # 当前记录的判据抛异常时，生成器关闭仍保留尚未核验的记录。
                self.proof[key] = {**page, "pending": pending[visited:]}
            if not pending and not page["eof"]:
                # 可移植游标在回放或流量受限时可以交出空的未完成页。
                raise _RetirementSlice("owner retirement directory replay pending")
            if checked_page is not None:
                checked_page(previous, page)
            page = self.proof[key]
        self.stamp(directory, directory=True)

    def json_object(self, parent: Path, parts: tuple[str, ...], *, witness=False):
        check_io_deadline(self.deadline)
        path = parent.joinpath(*parts)
        is_kept_path = resolve_kept_path(path) is not None
        if witness and not is_kept_path and self.home is not None and path.is_relative_to(self.home):
            directory = path.parent
            while directory != self.home:
                self.stamp(directory, directory=True)
                directory = directory.parent
        before = self.stamp(path, witness=witness)
        if before is None:
            return None
        if self.home is not None and before[4] > self.bytes_left and self.bytes_left < STORAGE_LANE_SLICE_BYTES:
            raise _RetirementSlice("owner retirement byte budget exhausted")
        if is_kept_path:
            raw = kept_files.probe_read_bytes(path, max_bytes=self.bytes_left)
        else:
            raw = read_bytes_beneath(parent, parts, max_bytes=self.bytes_left)
        if raw is None or before != self.stamp(path, witness=witness):
            raise BlockingIOError("owner retirement record changed")
        self.bytes_left -= len(raw)
        check_io_deadline(self.deadline)
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("owner retirement record is not an object")
        return value


def _retirement_source_stamp(path, *, directory=False):
    if directory and resolve_kept_dir_ref(Path(path)) is not None:
        gen = kept_files.probe_dir_generation(Path(path))
        return None if gen is None else tuple(gen)
    if not directory and resolve_kept_path(Path(path)) is not None:
        return kept_files.probe_file_stamp(Path(path))
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    valid = S_ISDIR(info.st_mode) if directory else S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid:
        raise OSError("owner retirement source type changed")
    return _directory_metadata(info)


_RETIREMENT_RUNTIME_PAGES: OrderedDict = OrderedDict()
_RETIREMENT_RUNTIME_PAGES_LOCK = threading.Lock()


def _retirement_terminal_tree_node(conn, agent):
    run_id = agent["agent_run_id"]
    attempt_id = agent["current_attempt_id"]
    if (not isinstance(run_id, str) or not run_id or not isinstance(agent["parent_agent_run_id"], str)
            or not isinstance(attempt_id, str) or agent["status"] not in AGENT_RUN_TERMINAL_STATUSES):
        return False
    if attempt_id and (
        agent["attempt_run_id"] != run_id
        or agent["attempt_generation"] != agent["current_attempt_generation"]
        or agent["attempt_status"] not in _QUIESCENT_ATTEMPT_STATUSES
    ):
        return False
    return conn.execute(
        "SELECT 1 FROM resource_locks WHERE canonical_scope=?", (exec_lock_scope(run_id),),
    ).fetchone() is None


@dataclass
class _RetirementTreeProgress:
    task_run_id: str
    node_cursor: int | None = None
    root: sqlite3.Row | None = None
    nodes_complete: bool = False


def _retirement_runtime_tree_page(conn, read, tree, created_at, now):
    if not tree.nodes_complete:
        remaining = read.entries
        cursor = tree.node_cursor
        after = " AND ar.rowid>?" if cursor is not None else ""
        # 额外一项只定位下一片。首片至少需探测两项，才能证明空尝试节点真是单根。
        limit = remaining + 1
        agents = conn.execute(
            "SELECT ar.rowid AS node_rowid, parent.rowid AS parent_rowid, "
            "ar.agent_run_id, ar.status, ar.status AS run_status, ar.current_attempt_id, "
            "ar.current_attempt_generation, ar.parent_agent_run_id, ar.role, ar.created_at, "
            "aa.status AS attempt_status, aa.agent_run_id AS attempt_run_id, aa.attempt_generation "
            "FROM agent_runs ar INDEXED BY idx_agent_runs_task_run "
            "LEFT JOIN agent_attempts aa ON aa.attempt_id=ar.current_attempt_id "
            "LEFT JOIN agent_runs parent ON parent.agent_run_id=ar.parent_agent_run_id "
            "AND parent.task_run_id=ar.task_run_id "
            f"WHERE ar.task_run_id=?{after} ORDER BY ar.rowid LIMIT ?",
            (tree.task_run_id, *((cursor,) if cursor is not None else ()), limit),
        ).fetchall()
        if cursor is None and _retirement_unstarted_root(conn, agents, created_at, now):
            read.entries -= 1
            return True
        for agent in agents:
            if read.entries <= 0 or time.monotonic() >= read.deadline:
                return False
            read.entries -= 1
            if not _retirement_terminal_tree_node(conn, agent):
                return False
            if agent["parent_agent_run_id"]:
                # 父节点必须在同一树并比子项更早登记；严格递减的物理顺序排除环。
                parent_rowid = agent["parent_rowid"]
                if parent_rowid is None or parent_rowid >= agent["node_rowid"]:
                    return False
            elif tree.root is not None:
                return False
            else:
                tree.root = agent
            tree.node_cursor = agent["node_rowid"]
        tree.nodes_complete = True
    if tree.root is None or time.monotonic() >= read.deadline:
        return False
    # 所有节点和边已经逐片核验；原预检还在同代快照里检全树未结效果。
    return _preview_task_run_agent_tree(conn, tree.task_run_id, (tree.root,))["eligible"]


def _retirement_unstarted_root(conn, agents, created_at, now):
    if len(agents) != 1 or agents[0]["parent_agent_run_id"] or agents[0]["role"] != "main":
        return False
    agent = agents[0]
    started_at = agent["created_at"]
    return (type(started_at) in (float, int) and math.isfinite(started_at) and started_at > 0
            and now - max(created_at, started_at) >= _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS
            and _orphan_created_has_no_execution(conn, agent))


@dataclass
class _RetirementRuntimeProgress:
    generation: tuple
    checked_at: float
    run_cursor: tuple[str, str, int] | None = None
    runs_complete: bool = False
    task_cursor: tuple[float, str] | None = None
    tasks_complete: bool = False
    tree: _RetirementTreeProgress | None = None


def _runtime_run_retirement_page(conn, read, cursor):
    """先续同键的 rowid，再跳到下一索引键，避免大量重复键重扫前缀。"""
    query = f"""SELECT run.run_id, run.task_run_id, run.rowid, run.status, task.closed_at
                  FROM agent_runs run INDEXED BY idx_agent_runs_current_run
                  LEFT JOIN task_runs task ON task.task_run_id=run.task_run_id
                 WHERE {_RUN_OPEN.replace("status", "run.status")}"""
    order = " ORDER BY run.run_id,run.task_run_id,run.rowid LIMIT ?"
    limit = read.entries + 1
    if cursor is None:
        return conn.execute(query + order, (limit,)).fetchall()
    run_id, task_run_id, rowid = cursor
    same_key = conn.execute(
        query + " AND run.run_id=? AND run.task_run_id=? AND run.rowid>?" + order,
        (run_id, task_run_id, rowid, limit),
    ).fetchall()
    if len(same_key) < limit:
        same_key.extend(conn.execute(
            query + " AND run.run_id=? AND run.task_run_id>?" + order,
            (run_id, task_run_id, limit - len(same_key)),
        ).fetchall())
    if len(same_key) < limit:
        same_key.extend(conn.execute(
            query + " AND run.run_id>?" + order,
            (run_id, limit - len(same_key)),
        ).fetchall())
    return same_key


def _runtime_unanchored_run_debt(conn, read, progress):
    for run_id, task_run_id, rowid, status, closed_at in _runtime_run_retirement_page(conn, read, progress.run_cursor):
        if read.entries <= 0 or time.monotonic() >= read.deadline:
            return True
        read.entries -= 1
        if (type(run_id) is not str or type(task_run_id) is not str
                or (status in ("", "created") and closed_at != 0)):
            return True
        progress.run_cursor = (run_id, task_run_id, rowid)
    progress.runs_complete = True
    return False


def _runtime_task_retirement_debt(conn, read, progress, now):
    """按页核验旧任务终态树及未启动单根。"""
    if progress.tasks_complete:
        return False
    cursor = progress.task_cursor
    after = " AND (created_at,task_run_id)>(?,?)" if cursor is not None else ""
    rows = conn.execute(
        "SELECT created_at, task_run_id FROM task_runs INDEXED BY idx_task_runs_open_page "
        f"WHERE closed_at=0{after} ORDER BY created_at,task_run_id LIMIT ?",
        (*(cursor or ()), read.entries + 1),
    ).fetchall()
    for task in rows:
        if read.entries <= 0 or time.monotonic() >= read.deadline:
            break
        created_at = task["created_at"]
        if type(created_at) not in (float, int) or not math.isfinite(created_at) or created_at <= 0:
            break
        task_run_id = task["task_run_id"]
        if not isinstance(task_run_id, str) or not task_run_id:
            break
        if progress.tree is None or progress.tree.task_run_id != task_run_id:
            progress.tree = _RetirementTreeProgress(task_run_id)
        if not _retirement_runtime_tree_page(conn, read, progress.tree, created_at, now):
            break
        progress.tree = None
        progress.task_cursor = (created_at, task["task_run_id"])
    else:
        progress.tasks_complete = True
    return not progress.tasks_complete


def _runtime_retirement_debt(home, conn, read, generation):
    # 单个退役工位独占一个 owner 的续点。锁只保护有界 LRU，不跨 SQLite 读取。
    key = (threading.get_ident(), str(home))
    now = time.time()
    with _RETIREMENT_RUNTIME_PAGES_LOCK:
        progress = _RETIREMENT_RUNTIME_PAGES.pop(key, None)
    if progress is None or progress.generation != generation or progress.checked_at > now:
        progress = _RetirementRuntimeProgress(generation, now)
    try:
        if not progress.runs_complete and _runtime_unanchored_run_debt(conn, read, progress):
            return True
        return _runtime_task_retirement_debt(conn, read, progress, now)
    finally:
        with _RETIREMENT_RUNTIME_PAGES_LOCK:
            _RETIREMENT_RUNTIME_PAGES[key] = progress
            while len(_RETIREMENT_RUNTIME_PAGES) > _FACT_MAX_ENTRY_COUNT:
                _RETIREMENT_RUNTIME_PAGES.popitem(last=False)


def _runtime_retirement_present(home, read):
    primary = runtime_db_path(home)
    legacy = home / "data" / primary.name
    sources = (primary, legacy)
    stamps = tuple(read.stamp(path) for path in sources)
    for path, stamp in zip(sources, stamps, strict=True):
        wal = read.stamp(Path(f"{path}-wal"))
        journal = read.stamp(Path(f"{path}-journal"))
        if journal is not None or (wal is not None and stamp is None):
            raise BlockingIOError("owner retirement runtime publication pending")
    present = tuple(runtime_evidence_paths(home))
    if not present:
        return False
    if len(present) > 1:
        raise BlockingIOError("owner retirement runtime authority is ambiguous")

    from .io.sqlite_pool import sqlite_fd_sampling_slice

    # FD 采样仍须让出拥挤的工位。只给校准本身计时，不扣掉先前读目录花的时间。
    with (sqlite_fd_sampling_slice(time.monotonic() + STORAGE_LANE_SLICE_MS / 1000),
          _quiescent_probe_connection(home, deadline=read.deadline) as conn):
        if conn is None:
            raise BlockingIOError("owner retirement runtime authority unavailable")
        conn.execute("BEGIN")
        confirmed = conn.execute("""SELECT
            EXISTS(SELECT 1 FROM resource_locks lock INDEXED BY idx_resource_locks_lease
                   JOIN agent_attempts attempt ON attempt.attempt_id=lock.attempt_id
                   JOIN agent_runs run ON run.agent_run_id=attempt.agent_run_id
                   WHERE lock.lease_expires_at>? AND lock.canonical_scope=?||run.agent_run_id
                     AND lock.attempt_generation=run.current_attempt_generation
                     AND lock.attempt_id=run.current_attempt_id
                     AND lock.workspace_epoch=run.workspace_epoch
                     AND attempt.status IN ('pending', 'running') AND run.status IN ('', 'created'))
            OR EXISTS(SELECT 1 FROM wake_queue INDEXED BY idx_wake_queue_due WHERE status IN ('pending', 'claimed'))
            OR EXISTS(SELECT 1 FROM outbox_entries INDEXED BY idx_outbox_status_retry
                      WHERE status IN ('PENDING', 'FAILED', 'IN_FLIGHT'))
        """, (time.time(), EXEC_LOCK_SCOPE_PREFIX)).fetchone()[0]
        if confirmed:
            return True
        # 历史未闭合行可能只剩投影。它们只阻止空闲证明，不单独证明当前有人执行。
        unresolved = conn.execute(
            "SELECT 1 FROM agent_attempts INDEXED BY idx_agent_attempts_open_time "
            f"WHERE {open_attempt()} AND status IN ('pending', 'running') LIMIT 1"
        ).fetchone()
        if unresolved is not None:
            return None
        generation = (tuple(read.stamps.items()), conn.execute("PRAGMA schema_version").fetchone()[0])
        return None if _runtime_retirement_debt(home, conn, read, generation) else False


def _retirement_store_roots(home, read, current_store):
    workspaces = home / "workspace" / "runtime" / "workspaces"
    roots = dict.fromkeys((home / "conversations", home / "data" / "conversations"))
    if current_store is not None:
        roots[Path(current_store)] = None
    yield from roots
    seen = set(roots)
    with closing(read.names(workspaces)) as names:
        for name in names:
            workspace = workspaces / name
            mode = workspace.lstat().st_mode
            if S_ISLNK(mode):
                raise OSError("owner retirement workspace projection is a symlink")
            if S_ISDIR(mode):
                read.stamp(workspace, directory=True)
                root = workspace / "conversations"
                if root not in seen:
                    seen.add(root)
                    yield root
    for fam_name in ("user_ws_wake_urgent", "user_ws_wake_normal"):
        for ws_name in kept_files.probe_wildcard_prefixes(home, fam_name):
            root = workspaces / ws_name / "conversations"
            if root not in seen:
                seen.add(root)
                yield root


def _retirement_links_present(home, root, read):
    directory = root / "tasks"
    # 复用既有发现车道已完整确认的终态目录。权威写者原子替换链接，目录换代立即废弃。
    before = read.stamp(directory, directory=True)
    if before is None:
        return False
    key = f"{directory}:link:*.json"
    if _DIRECTORY_SCAN_LOCK.acquire(blocking=False):
        try:
            cached = _FACT_DIRECTORY_CACHE.get(key)
        finally:
            _DIRECTORY_SCAN_LOCK.release()
        if (cached is not None and cached.dir_fp == before and cached.terminal_links_verified
                and not cached.live_names
                and time.monotonic() - cached.verified_at < _HISTORY_REVERIFY_SECONDS
                and before == read.stamp(directory, directory=True)):
            return False
    # 只用原生目录的六元代次，混合库目录仍由原分页核实。核过回执和最终退席前都要现查。
    coverage = None
    if len(before) == 6 and directory.is_relative_to(home):
        coverage = _closed_link_receipt(home, directory, before)
        if coverage is not None and coverage.complete and before == read.stamp(directory, directory=True):
            return False
        if coverage is not None and coverage.cursor:
            read.proof.setdefault("home:" + directory.relative_to(home).as_posix(), {"cursor": coverage.cursor})

    # 退役和发现共用同一个终态前缀。只续上逐条读完的整页，不能把一般退役游标当成终态证明。
    def checked_page(previous, current):
        if coverage is None or previous.get("pending") or coverage.cursor != previous.get("cursor", {}):
            return
        # 多目录共享本拍余量。首片未到末尾不等于目录超过整页，小目录仍逐文件确认原地恢复。
        if not coverage.cursor and (current["eof"] or len(step_looks.names(
                directory, limit=STORAGE_LANE_SLICE_ENTRIES)) <= STORAGE_LANE_SLICE_ENTRIES):
            return
        read.stamp(directory, directory=True)
        coverage.cursor, coverage.complete = current["cursor"], current["eof"]
        coverage.save(home, read.deadline)

    incomplete = False
    with closing(read.names(directory, checked_page=checked_page)) as names:
        for name in names:
            if not name.endswith(".json"):
                continue
            payload = read.json_object(directory, (name,))
            if payload is None or payload.get("task_id") != Path(name).stem:
                raise ValueError("owner retirement task-link identity is unconfirmed")
            status = payload.get("status")
            if status == THREAD_TASK_LINK_ACTIVE_STATUS:
                # 主执行已经结束也不能证明关联本身已关闭。
                coverage = None
                result = _retirement_active_link(home, payload, read)
                if result is True:
                    return True
                incomplete |= result is None
                read.incomplete |= result is None
            elif not conversation_task_link_is_terminal(status):
                raise ValueError("owner retirement task-link status is unconfirmed")
    return None if incomplete else False


def _retirement_active_link(home, link, read):
    task_id = link["task_id"]
    for database in (runtime_db_path(home), home / "data" / "runtime.db"):
        for suffix in ("", "-wal", "-journal"):
            read.stamp(Path(f"{database}{suffix}"), witness=True)
    authority = _read_discovery_task_authority(home, task_id, read.deadline)
    if authority is not True:
        return authority
    state_path = _discovery_state_path(home, link.get("task_path"))
    if state_path is None:
        state_path = _discovery_indexed_state_path(home, task_id, read)
    state = read.json_object(home, state_path, witness=True) if state_path is not None else None
    if state is None or not _discovery_state_matches(home, state, task_id):
        return None
    status = str(state.get("status") or "").strip().upper()
    if status in _UNFINISHED_RUN_STATUSES:
        return True
    return False if status in _SETTLED_LEDGER_STATUSES else None


def _retirement_conversation_present(home, root, read, now):
    root_stamp = read.stamp(root, directory=True)
    urgent_stamp = read.stamp(root.joinpath("wake_queue", "urgent"), directory=True)
    normal_stamp = read.stamp(root.joinpath("wake_queue", "normal"), directory=True)
    if root_stamp is None and urgent_stamp is None and normal_stamp is None:
        return False
    for parts in (("wake_queue", "attempts"), ("progress_policies",)):
        read.stamp(root.joinpath(*parts), directory=True)
    complete, signals, due = owner_wake_schedule(
        home, _pending_owner_id(home), root, advance=False, planner_deadline=read.deadline,
    )
    if complete:
        if signals or (due is not None and due <= now):
            return True
        if due is not None:
            read.future_due = min(read.future_due, due)
    else:
        for kind in ("urgent", "normal"):
            with closing(read.names(root / "wake_queue" / kind)) as names:
                for name in names:
                    if name.endswith(".json"):
                        if read.json_object(root, ("wake_queue", kind, name)) is None:
                            raise BlockingIOError("owner retirement wake record disappeared")
                        due = _wake_backoff_due(read.json_object(root, ("wake_queue", "attempts", name)), name[:-5], now)
                        if due is None:
                            return True
                        read.future_due = min(read.future_due, due)
        with closing(read.names(root / "progress_policies")) as names:
            for name in names:
                if not name.endswith(".json"):
                    continue
                policy = read.json_object(root, ("progress_policies", name))
                if policy is None:
                    raise BlockingIOError("owner retirement progress policy disappeared")
                due = policy.get("next_due_at")
                if policy.get("enabled", True):
                    if due is None:
                        return True
                    due = float(due)
                    if not math.isfinite(due):
                        raise ValueError("owner retirement policy deadline is not finite")
                    if due <= now:
                        return True
                    read.future_due = min(read.future_due, due)
    return _retirement_links_present(home, root, read)


def _retirement_subagents_present(home, read):
    agents = home / "agents"
    read.stamp(agents, directory=True)
    stamp = _agents_stamp(home)
    if stamp is None:
        return False
    if not _small_agent_inventory(home, stamp):
        receipt, pending, _ = _owner_pending_index(home).pending_wake_summary(deadline=read.deadline)
        if (not receipt or not receipt["complete"] or receipt["stamp"] != stamp
                or time.time() >= receipt["next_repair_at"] or pending_projection_changes(home, "wake")
                or stamp != _agents_stamp(home)):
            raise BlockingIOError("owner retirement subagent coverage unavailable")
        return pending
    with closing(read.names(agents)) as names:
        for name in names:
            try:
                info = (agents / name).lstat()
            except FileNotFoundError:
                raise BlockingIOError("owner retirement subagent projection changed") from None
            if S_ISLNK(info.st_mode):
                raise OSError("owner retirement subagent projection is a symlink")
            if not S_ISDIR(info.st_mode):
                continue
            state = read.json_object(agents, (name, "state.json"), witness=True)
            if state is None or not isinstance(state.get("status"), str):
                raise ValueError("owner retirement subagent state unavailable")
            status = state["status"].strip().upper()
            if state.get("runtime_closeout_pending") or status in _UNFINISHED_RUN_STATUSES:
                return True
            if status not in _SETTLED_LEDGER_STATUSES:
                raise ValueError("owner retirement subagent status is unconfirmed")
    return False


def _retirement_processes_present(home, read):
    from .tooling.process_session_store import (
        _REDO_FILE,
        _completion_pending,
        process_session_store_root,
        validate_process_record,
    )

    root = process_session_store_root(home, home)
    if read.stamp(root, directory=True) is None:
        return False
    if read.stamp(root / _REDO_FILE) is not None:
        raise BlockingIOError("owner retirement process publication pending")
    with closing(read.names(root)) as names:
        for name in names:
            if not fnmatchcase(name, "bg-*.json"):
                continue
            payload = read.json_object(root, (name,))
            if payload is None:
                raise BlockingIOError("owner retirement process record disappeared")
            record = validate_process_record(payload)
            if record["session_id"] != Path(name).stem:
                raise ValueError("owner retirement process identity is unconfirmed")
            if (record.get("activation_scope") is None and record.get("status") != "unknown"
                    and _completion_pending(record)):
                return True
    return False


def _scheduler_recovery_pending(ledger):
    from .scheduler.monitor_attention import retryable_notices
    from .scheduler.monitor_state import cancellation_pending
    from .scheduler.repository import parse_scheduler_job

    jobs = ledger.get("jobs")
    now = time.time()
    # A deletion can archive a queued run before publishing its wake. The existing cancel
    # phase still has to verify the exact terminal and resources once after a cold restart.
    for job in jobs.values() if isinstance(jobs, dict) else ():
        if cancellation_pending(job):
            return True
        # The retry cap is authoritative only on a validated manual-review receipt.
        if isinstance(job, dict) and job.get("cancel_pending_run_ids"):
            _parsed, error = parse_scheduler_job(job, ledger.get("owner"))
            if error:
                return True
        if any(row.get("retry_at", 0) <= now for row in retryable_notices(job)):
            return True
    return False


# 只为下一次真实预约留出一个短窗口；没有下一轮的 owner 不续租。
SCHEDULER_WARM_LEAD_SECONDS = 60.0


def _upcoming_scheduler_round(ledger, now, *, expected=None):
    from .scheduler.due_index import _job_due_times

    return any(now < due <= now + SCHEDULER_WARM_LEAD_SECONDS and (expected is None or due == expected)
               for job in ledger["jobs"].values() if job.get("status") == "active" and job.get("next_run_at")
               for due in _job_due_times(job, (), now, scheduled_only=True))


def scheduler_warm_candidate(root, owner, *, now, due):
    """索引只给时间提示；冷构建前在工位核对规范 owner、监控和时间，不为已删目录补建用户。"""
    from .user_space.owner_resolver import resolve_owner_home

    home = resolve_owner_home(root, owner)
    raw = read_bytes_beneath(home.root, (*home.scheduler_dir.relative_to(home.root).parts, "store.json"),
                             max_bytes=STORAGE_LANE_SLICE_BYTES)
    if not raw:
        return False
    ledger = json.loads(raw)
    expected = {"provider": owner.provider, "kind": owner.owner_kind, "id": home.owner_id}
    return (ledger.get("owner") == expected and not ledger.get("runs")
            and _upcoming_scheduler_round(ledger, now, expected=due))


def _rechecking_one_cancellation(home, ledger, hint):
    from .scheduler import watchdog
    from .scheduler.schedule import compute_next_run

    # 原始墓碑、唯一等待轮和取消版本都要匹配；有第二个义务就不能为此次复查让位。
    if len(ledger["runs"]) != 1 or len(ledger["jobs"]) != 1 or not hint.current():
        return False
    run = ledger["runs"].get(hint.run_id)
    job = ledger["jobs"].get(hint.job_id)
    return (bool(run) and bool(job) and run.get("thread_id") == hint.thread_id
            and run.get("job_id") == hint.job_id and run.get("cancel_requested_at") == hint.requested_at
            and not run.get("dispatch_retired") and not run.get("pending_effects")
            and not run.get("wake_signal_id") and not run.get("runner_pid")
            and not run.get("active_effects") and run.get("delivery_status") != "pending"
            and not watchdog.due_entries(ledger, compute_next_run)
            and job.get("cancel_pending_run_ids") == [hint.run_id]
            and _only_deleted_cancellations(ledger, home))


def _retirement_scheduler_present(home, read, now, recheck=None):
    from .assets.workspace_assets import _BATCH_FILE
    from .scheduler.due_index import _earliest_due_at

    if read.stamp(home / _BATCH_FILE) is not None:
        raise BlockingIOError("owner retirement scheduler publication pending")
    ledger = read.json_object(home, ("data", "scheduler", "store.json"))
    if ledger is None:
        return False
    if (not isinstance(ledger.get("runs"), dict) or not isinstance(ledger.get("jobs"), dict)
            or any(not isinstance(row, dict) or not isinstance(row.get("status"), str)
                   for name in ("runs", "jobs") for row in ledger[name].values())):
        raise ValueError("owner retirement scheduler ledger is malformed")
    if recheck is not None and _rechecking_one_cancellation(home, ledger, recheck):
        return OwnerRetirementState.RECHECK
    if any(row["status"] in {"queued", "claimed", "running", "waiting"} for row in ledger["runs"].values()):
        return True
    if _scheduler_recovery_pending(ledger):
        return True
    due = _earliest_due_at(ledger, now=now)
    if due:
        read.future_due = min(read.future_due, due)
    return 0 < due <= now or (now < due <= now + SCHEDULER_WARM_LEAD_SECONDS
                              and _upcoming_scheduler_round(ledger, now))


def _retirement_receipt_parts(current_store):
    scope = str(current_store) if current_store is not None else ""
    key = hashlib.sha256(os.fsencode(scope)).hexdigest()
    return (*_OWNER_SCAN_RECEIPT_DIR, "retire-" + key + ".json")


def _restore_retirement_read(read, home, current_store, old, now):
    read.home = home
    read.current_store = None if current_store is None else Path(current_store)
    if not old or not old.get("proof"):
        return
    try:
        due = old.get("due")
        if old["observed_at"] > now or (due is not None and (not math.isfinite(due) or due <= now)):
            return
        proof = {key: _validated_directory_cursor(value) for key, value in old["proof"].items()}
        witnesses = {}
        for key, (directory, stamp) in old["witnesses"].items():
            if type(directory) is not bool or (stamp is not None and
                    (len(stamp) not in (6, 10) or any(type(value) is not int for value in stamp))):
                raise ValueError("invalid owner retirement witness")
            read.witness_path(key)
            witnesses[key] = [directory, stamp]
        if any(not witnesses.get(key, [False])[0] for key in proof):
            raise ValueError("owner retirement cursor lacks directory witness")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return
    read.proof = proof
    read.witnesses = witnesses
    read.future_due = math.inf if due is None else due
    read.incomplete = old.get("incomplete") is not False


def _finish_retirement_receipt(home, parts, old, read, now, *, partial=False):
    if not partial and not (old and old.get("proof")):
        return
    updated = {}
    if partial and read.proof:
        updated = {"proof": read.proof, "witnesses": read.witnesses,
                   "due": None if read.future_due == math.inf else read.future_due,
                   "observed_at": now, "incomplete": read.incomplete}
    _publish_scan_receipt(home, parts, old, updated, deadline=read.deadline)


def owner_retirement_readiness(home: Path, *, current_store=None, deadline=None, recheck=None, on_page=None) -> OwnerRetirementState:
    """批次期限只控制入场。进来后读完一页，条数和字节用完仍按原游标续办。"""
    home = Path(home)
    if deadline is not None and time.monotonic() >= deadline:
        return OwnerRetirementState.UNKNOWN
    with kept_files.readonly_probe_scope(home, scope="user"):
        return _owner_retirement_readiness_in_scope(
            home, current_store=current_store, deadline=math.inf, recheck=recheck, on_page=on_page,
        )


def _owner_retirement_readiness_in_scope(home: Path, *, current_store=None, deadline: float, recheck=None, on_page=None) -> OwnerRetirementState:
    read = _RetirementRead(deadline, home=home, current_store=Path(current_store) if current_store is not None else None)
    now = time.time()
    parts = _retirement_receipt_parts(current_store)
    old = None
    try:
        if read.stamp(home, directory=True) is None:
            return OwnerRetirementState.UNKNOWN
        if current_store is not None and read.stamp(Path(current_store), directory=True) is None:
            return OwnerRetirementState.UNKNOWN
        old = _scan_receipt(home, parts)
        _restore_retirement_read(read, home, current_store, old, now)
        if current_store is not None:
            read.stamp(Path(current_store), directory=True)
        # 已有运行或即将到期就不能退役。续页先还给原游标预算，取消复查仍留在末尾核验。
        schedule = None
        if (not read.proof and recheck is None
                and read.stamp(home / "data" / "scheduler" / "store.json") is not None):
            schedule = _retirement_scheduler_present(home, read, now)
            if schedule is True:
                return OwnerRetirementState.PRESENT
        runtime = _runtime_retirement_present(home, read)
        if runtime is True:
            return OwnerRetirementState.PRESENT
        unknown = runtime is None
        with closing(_retirement_store_roots(home, read, current_store)) as roots:
            for root in roots:
                result = _retirement_conversation_present(home, root, read, now)
                if result is True:
                    return OwnerRetirementState.PRESENT
                unknown |= result is None
        if _retirement_subagents_present(home, read) or _retirement_processes_present(home, read):
            return OwnerRetirementState.PRESENT
        if schedule is None:
            schedule = _retirement_scheduler_present(home, read, now, recheck)
        if schedule is True:
            return OwnerRetirementState.PRESENT
        if unknown or read.incomplete:
            # 精确状态缺失时旧目录可以补正事实，部分覆盖不能签发负事实。
            if _has_unfinished_task_ledger(home, read=read) is True:
                return OwnerRetirementState.PRESENT
            result = OwnerRetirementState.UNKNOWN
        else:
            read.verify()
            if schedule is OwnerRetirementState.RECHECK:
                if read.future_due < time.time() + (recheck.due - time.monotonic()):
                    return OwnerRetirementState.PRESENT
                result = OwnerRetirementState.RECHECK
            else:
                result = OwnerRetirementState.SETTLED
        _finish_retirement_receipt(home, parts, old, read, now)
        if on_page is not None and read.entries <= 0:
            on_page()
        return result
    except _RetirementSlice:
        try:
            _finish_retirement_receipt(home, parts, old, read, now, partial=True)
            if on_page is not None:
                on_page()
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError, sqlite3.Error):
        try:
            _finish_retirement_receipt(home, parts, old, read, now)
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    return OwnerRetirementState.UNKNOWN


def _owner_has_hard_facts(
    owner_home: Path, *, deadline_out: list[float] | None = None,
) -> bool | None | Literal["settling"]:
    from .conversation.process_events import owner_has_pending_process_completions

    partial = False
    for store_root in _store_roots(owner_home):
        complete, has_signals, due = owner_wake_schedule(
            owner_home, _pending_owner_id(owner_home), store_root, advance=False,
        )
        if complete and not has_signals and (due is None or due > time.time()):
            if due is not None:
                _add_deadline(deadline_out, due)
            continue
        wake = _has_pending_wake_signal(store_root, owner_home=owner_home, deadline_out=deadline_out)
        if wake is True:
            return True
        policy = _has_enabled_progress_policy(store_root, owner_home=owner_home, deadline_out=deadline_out)
        if policy is True:
            return True
        partial |= wake is None or policy is None
    if owner_has_pending_process_completions(owner_home):
        return True
    runtime_wake = _owner_runtime_wake_due(owner_home, deadline_out)
    if runtime_wake is True or _has_unfinished_subagent_run(owner_home, deadline_out=deadline_out):
        return True
    scheduler = _has_due_scheduler_fact(owner_home, deadline_out=deadline_out, classify_settlement=True)
    if scheduler is True:
        return True
    ledger = _has_unfinished_task_ledger(owner_home, deadline_out=deadline_out)
    if scheduler == "settling":
        # 已发现的硬事实只有已删除计划的取消。其它源超时/未完页不等于新入站：
        # 仍登记硬事实并继续发现，但不让一次未完成观察冲掉席位。任何正唤醒、
        # 活动任务及独立的请求路登记都越过队列。退场另须完整的 SETTLED 证明。
        return True if ledger is True else "settling"
    return None if ledger is False and (partial or runtime_wake is None) else ledger


def _owner_runtime_wake_due(owner_home: Path, deadline_out: list[float] | None) -> bool | None:
    path = runtime_db_path(owner_home)
    in_probe, _ = kept_files.current_readonly_probe_connection(owner_home, scope="user")
    if in_probe:
        try:
            _, conn = kept_files.current_readonly_probe_connection(owner_home, scope="user")
            if conn is None:
                return False
            deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
            repo = RuntimeRepository(path, read_only=True, existing_only=True)
            due = repo.runtime_wake_deadline_for_discovery(now=time.time(), deadline=deadline)
        except (OSError, StoreSchemaNewerError, TypeError, ValueError, RuntimeError, sqlite3.Error) as exc:
            _report_owner_wake_runtime_db_unreadable(owner_home, exc)
            return None
        if due is None:
            return False
        if not math.isfinite(due):
            return None
        if due <= time.time():
            return True
        _add_deadline(deadline_out, due)
        _FACTS_UNSETTLED.set(True)
        return False
    try:
        if not S_ISREG(path.lstat().st_mode):
            return None
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
        repo = RuntimeRepository(path, read_only=True, existing_only=True)
        due = repo.runtime_wake_deadline_for_discovery(now=time.time(), deadline=deadline)
    except (OSError, StoreSchemaNewerError, TypeError, ValueError, sqlite3.Error):
        return None
    if due is None:
        return False
    if not math.isfinite(due):
        return None
    if due <= time.time():
        return True
    _add_deadline(deadline_out, due)
    _FACTS_UNSETTLED.set(True)  # 准点唤醒靠每轮登记补挂定时器，不能因库没变就不再登记。
    return False


# LLM: 只是看一眼。按写进程的办法打开会补建库结构、收老文件，把这个人的库改了，安静依据就永远立不住。
# 函数用途: 这个人待整理的记忆来源此刻的版本；说不准时为空。
def _soft_revision(home):
    with kept_files.readonly_probe_scope(home, scope="user"):
        revision = curator_source_revision(home)
    config = _DISCOVERY_CURATOR_CONFIG.get()
    return f"{revision}:{config.revision()}" if revision and config is not None else revision


def _owner_has_soft_facts(owner_home: Path, *, deadline_out: list[float] | None = None) -> bool:
    return _has_pending_memory_curator_work(owner_home, deadline_out=deadline_out,
                                            curator_config=_DISCOVERY_CURATOR_CONFIG.get())


# LLM: 发现层只认结构化信号,与 CuratorService.run_if_due 同源;「无法证明没活=有活」已删——
# 真机 184 个 feishu 测试号被 state 缺失/每天必挂/对话即挂三条过宽判定天天挂起,
# 占满 64 容量运行池,真活的 user-a/user-b 被 LRU 逐出饿死(探针实锤)。
# 函数用途: 让 scoped owner 在 Gateway 重启或 LRU 逐出后重新进入既有后台 lane。
def _owner_memory_enabled(owner_home: Path) -> bool:
    """owner memory_policy 总闸(唯一 authority:判定走 canonical effective_memory_enabled,
    读取走 canonical read_json_object_report,与 resolve_effective_owner_policy 同源)。

    文件缺失视为开启(老 owner 兼容)、坏 JSON 视为开启(发现层不因解析失败误杀,
    与「无法证明没活=有活」已删后的宽容语义一致)——只有显式 enabled=false 才短路。"""
    from .common.json_io import read_json_object_report
    from .user_space.owner_policy import effective_memory_enabled

    report = read_json_object_report(
        owner_home / "memory_policy.json", context="owner_wake.memory_policy"
    )
    return effective_memory_enabled(report.payload)


_memory_read_index_blocked_lock = threading.Lock()
_memory_read_index_blocked_until: dict[str, float] = {}


# LLM: 消除 curator candidate 派生路径与 discovery owner_home_dir 的符号链接别名差异，不访问磁盘索引。
# 函数用途: 为指定 owner_home 生成进程内读索引退避表的规范化键。
def _memory_read_index_key(owner_home: Path) -> str:
    return os.path.realpath(os.fspath(owner_home))


# LLM: 必须在 _memory_read_index_blocked_lock 锁内调用；清理已到期退避项防止多 owner 字典无界增长。
# 函数用途: 从进程内读索引退避表移除已到期的条目。
def _prune_expired_memory_read_index_blocked_locked(now: float) -> None:
    expired = [
        key
        for key, deadline in _memory_read_index_blocked_until.items()
        if deadline <= now
    ]
    for key in expired:
        _memory_read_index_blocked_until.pop(key, None)


# LLM: 只维护进程内单调时钟退避窗口，不写入磁盘文件或新增配置键；瞬态锁忙不得调用。
# 函数用途: 在读索引重建遇确定性失败后记录指定 owner 的退避截止时间。
def note_memory_read_index_blocked(owner_home: Path, retry_after_seconds: float) -> None:
    key = _memory_read_index_key(owner_home)
    now = time.monotonic()
    deadline = now + max(0.0, float(retry_after_seconds))
    with _memory_read_index_blocked_lock:
        _prune_expired_memory_read_index_blocked_locked(now)
        _memory_read_index_blocked_until.pop(key, None)
        if deadline > now:
            _memory_read_index_blocked_until[key] = deadline
            while len(_memory_read_index_blocked_until) > 16384:
                oldest = next(iter(_memory_read_index_blocked_until))
                _memory_read_index_blocked_until.pop(oldest, None)


# LLM: 只在读索引重建恢复执行并成功返回后解除退避，不修改磁盘文件或 state.json。
# 函数用途: 清除指定 owner 的进程内读索引重建退避标记。
def clear_memory_read_index_blocked(owner_home: Path) -> None:
    with _memory_read_index_blocked_lock:
        if not _memory_read_index_blocked_until:
            return
    key = _memory_read_index_key(owner_home)
    with _memory_read_index_blocked_lock:
        _memory_read_index_blocked_until.pop(key, None)


# 退避表通常为空：锁内可直接判定；非空时仍须在锁外解析目录别名，再在锁内读取当前记录。
# 函数用途: 判断指定 owner 的读索引重建当前是否处于确定性失败退避期内。
def memory_read_index_blocked(owner_home: Path) -> bool:
    with _memory_read_index_blocked_lock:
        if not _memory_read_index_blocked_until:
            return False
    key = _memory_read_index_key(owner_home)
    now = time.monotonic()
    with _memory_read_index_blocked_lock:
        _prune_expired_memory_read_index_blocked_locked(now)
        deadline = _memory_read_index_blocked_until.get(key)
        return deadline is not None and deadline > now


# LLM: 只查询正式长期记忆代次清单与读索引水位，不创建库或改写目录；缺失/部分状态触发后台增量续建，损坏由维护入口暴露错误。
# 函数用途: 判断指定 owner 的长期记忆派生读索引是否尚处于 missing/partial 待续建状态。
def _memory_read_index_pending(owner_home: Path) -> bool:
    if memory_read_index_blocked(owner_home):
        _FACTS_UNSETTLED.set(True)
        return False
    from .memory_store.read_index import MemoryReadIndex

    try:
        coverage = MemoryReadIndex(
            owner_home / "memory" / "long_term" / "memory.jsonl"
        ).coverage()
    except (OSError, UnicodeError, ValueError, TypeError):
        _FACTS_UNSETTLED.set(True)
        return False
    if coverage["status"] == "unavailable":
        _FACTS_UNSETTLED.set(True)
    return coverage["status"] in {"missing", "partial"}


def _has_pending_feedback_review(owner_home: Path) -> bool:
    from .memory_store.promotion import has_pending_memory_feedback_reviews

    if not runtime_db_path(owner_home).is_file():
        return False
    try:
        with _quiescent_probe_connection(owner_home) as conn:
            if conn is not None:
                return has_pending_memory_feedback_reviews(conn)
    except (OSError, ValueError, sqlite3.Error):
        _FACTS_UNSETTLED.set(True)
        return False
    _FACTS_UNSETTLED.set(True)
    return False


# LLM: 内部解析沿canonical模型，不公开转导类型；原退避、pending/旧lease和时间边界不变。
# 函数用途: 判断owner是否仍有原策展运行/输入事实，区别于候选来源资格与用户正式确认。
def _has_pending_memory_curator_work(
    owner_home: Path,
    *,
    deadline_out: list[float] | None = None,
    curator_config=None,
    timezone_name: str = "",
) -> bool:
    """策展软事实判定。

    LLM: ``deadline_out`` 可选收集"结论可能因时间改变"的最早墙钟时刻(退避到期、interval 到期、
    实际本地日终窗口),供缓存决定有效期；C显式传可信配置，默认使用原配置默认值和服务器本地时区。
    """
    if (curator_config is not None and not curator_config.enabled) or not _owner_memory_enabled(owner_home):
        return False  # 总闸关闭:curator 软活不判活(不占登记表工位,对称 skill 空快照)
    if _has_pending_feedback_review(owner_home):
        return True
    state_path = owner_home / "memory" / "curator" / "state.json"
    try:
        payload = json.loads(read_private_text(state_path))
        if not isinstance(payload, dict):
            return False
        state = _curator_models.MemoryCuratorState.from_dict(payload)
    except FileNotFoundError:
        from .memory_store.curator_due import candidate_source_present
        automatic = curator_config is None or curator_config.auto_promotion_policy != "manual_only"
        return (
            automatic and candidate_source_present(owner_home / "memory" / "candidates.jsonl")
            or _curator_input_newer_than(owner_home, 0.0)
            or (owner_home / "compact" / "archive").is_dir()
            or _memory_read_index_pending(owner_home)
        )
    except (OSError, UnicodeError, ValueError, TypeError):
        # 坏 state 不能证明有活;CuratorService 运行时会以结构化错误暴露,发现层不据此占工位
        _FACTS_UNSETTLED.set(True)
        return False
    return curator_work_is_due(owner_home,state,curator_config=curator_config,
        timezone_name=timezone_name,deadline_out=deadline_out)


# LLM: state须由原canonical reader提供，配置来自宿主；mtime仍只是候选粗筛，原service保batch/排除/turn_threshold，结果不授P3或执行。
# 函数用途: 用consumer同源clock和实际配置判断已读state的时间资格。
def curator_work_is_due(owner_home, state, *, curator_config=None, timezone_name="", deadline_out=None):
    from .memory_store.curator_due import (
        compact_thread_stamp,
        daily_finalize_due,
        interval_elapsed,
        localized_now,
        next_local_boundary,
        parse_time,
        unresolved_local_range,
    )
    from .memory_store.curator_models import MemoryCuratorConfig

    config = MemoryCuratorConfig() if curator_config is None else curator_config
    if not config.enabled or not _owner_memory_enabled(owner_home):
        return False
    now = time.time()
    current = localized_now(datetime.fromtimestamp(now,timezone.utc),timezone_name)
    retry = curator_retry_deadline(owner_home, state, now, config=curator_config)
    if retry is not None:
        _add_deadline(deadline_out, retry)
        return False
    if unresolved_local_range(state, current) is not None:
        return True
    for work in getattr(state, "pending_local_dates", ()):
        retry = parse_time(work["retry_at"])
        if work["source_range"]["kind"] == "input" and retry is not None:
            _add_deadline(deadline_out, retry.timestamp())
    if _memory_read_index_pending(owner_home):
        return True
    if state.pending_reasons or state.active_lease:
        return True
    if (owner_home / "compact" / "archive").is_dir():
        stamp = int(getattr(state, "compact_scan_stamp", "") or 0)
        if any(int(compact_thread_stamp(root / "threads") or 0) > stamp for root in _store_roots(owner_home)):
            return True
    from .memory_store.curator_due import candidate_scan_deadline, candidate_source_present
    scan_deadline = candidate_scan_deadline(state, config.interval_seconds,
        source_present=not state.candidate_scan_cursor and candidate_source_present(owner_home / "memory" / "candidates.jsonl")
    ) if config.auto_promotion_policy != "manual_only" else None
    if scan_deadline is not None:
        if now >= scan_deadline:
            return True
        _add_deadline(deadline_out, scan_deadline)
    if daily_finalize_due(state, current, config.daily_finalize_hour, window_seconds=config.interval_seconds):
        _add_deadline(deadline_out,next_local_boundary(current,timezone_name,0,next_day=True))
        return True
    # 今天已收尾时，下一次资格切换在明天的收尾时刻（设成 0 点就是今天午夜），同样给出绝对时刻。
    _add_deadline(deadline_out,next_local_boundary(current,timezone_name,config.daily_finalize_hour))
    success = parse_time(state.last_success_at)
    if success is None:
        return _curator_input_newer_than(owner_home,0.0)
    if interval_elapsed(state,current,config.interval_seconds):
        return _curator_input_newer_than(owner_home,success.timestamp())
    _add_deadline(deadline_out,success.timestamp()+config.interval_seconds)
    return False


def _add_deadline(deadline_out: list[float] | None, moment: float) -> None:
    """记录一个"结论可能因时间改变"的墙钟时刻(可选出口;None 表示调用方不需要)。"""
    if deadline_out is not None:
        deadline_out.append(float(moment))


# LLM: mtime 只用于发现“需要 tick”的 owner；真正 cursor/due 判定仍由 CuratorService 的结构化 state 完成。
# 函数用途: 检查 ConversationStore 消息或 owner audit 是否晚于最近成功策展。
def _curator_input_newer_than(owner_home: Path, timestamp: float) -> bool:
    roots = [*(root / "messages" for root in _store_roots(owner_home)), owner_home / "audit"]
    return any(_curator_directory_newer_than(root, timestamp) for root in roots)


# LLM: 只读目录；每个匹配文件只stat一次，读取异常保守判为有输入，不吞掉后续唤醒。
# 函数用途: 检查单个消息或audit目录是否存在晚于策展时间的非空输入。
def _curator_directory_newer_than(root: Path, timestamp: float) -> bool:
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.name.endswith(".jsonl"):
                    continue
                if _curator_entry_newer_than(entry, timestamp):
                    return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


# LLM: 单条消失只跳过该条，不提前结束整个目录；DirEntry缓存保证is_file不额外stat。
# 函数用途: 读取一条消息元数据并处理文件在枚举后消失的竞态。
def _curator_entry_newer_than(entry: os.DirEntry, timestamp: float) -> bool:
    try:
        st = entry.stat()
        return entry.is_file() and st.st_size > 0 and st.st_mtime > timestamp
    except FileNotFoundError:
        return False
    except OSError:
        return True


# LLM: deadline_out 收集最近一个可触发 job/rule 的有效到期时间（含 backoff_until 并跳过已有 waiting/活动 run 的规则），
#   到点时结论从 none 变成 hard；不传参时保持布尔语义。
# 函数用途: 从 owner 调度账本发现真正到期或待恢复的运行，避免 waiting 运行或退避期规则每秒空唤醒。
def _only_deleted_cancellations(payload, owner_home):
    """只给已删除且无其它投递或调度义务的取消留冷入口；有疑义仍走原硬登记。"""
    from .scheduler.monitor_attention import retryable_notices
    from .scheduler.monitor_state import cancellation_pending
    from .scheduler.repository import parse_scheduler_job, validate_scheduler_store

    try:
        owner = payload["owner"]
        if owner["id"] != _pending_owner_id(owner_home):
            return False
        store = validate_scheduler_store(payload, None, owner)
        if store.get("stall_batch") or store.get("health_dispatch") or store.get("health_due"):
            return False
        pending = False
        pending_ids = {}
        for key, raw in store["jobs"].items():
            job, error = parse_scheduler_job(raw, owner)
            if (error or not job or job["job_id"] != key or job["status"] != "deleted"
                    or job.get("next_run_at") != 0 or job.get("pending_rounds")
                    or retryable_notices(job, include_held=True)):
                return False
            pending |= cancellation_pending(job)
            pending_ids[key] = set(job.get("cancel_pending_run_ids", ()))
        for key, run in store["runs"].items():
            if (run["status"] != "waiting" or not run.get("cancel_requested_at")
                    or run.get("cancel_initiated_by") == "system"
                    or key != run["run_id"] or key not in pending_ids[run["job_id"]]):
                return False
        return pending
    except Exception:
        return False


def _has_due_scheduler_fact(
    owner_home: Path,
    *,
    deadline_out: list[float] | None = None,
    classify_settlement: bool = False,
) -> bool | Literal["settling"]:
    """Discover due jobs and recoverable nonterminal runs from the owner ledger."""

    path = owner_home / "data" / "scheduler" / "store.json"
    if not path.is_file():
        return False
    try:
        payload = json.loads(read_private_text(path))
    except (OSError, UnicodeError, ValueError):
        # Keep a broken scheduler ledger visible to the owner worker so its
        # runtime health can report the failure instead of silently sleeping.
        return True
    if not isinstance(payload, dict):
        return True
    # 进程可能在写入提醒后、发布唤醒前退出；已暂停的作业也有投递工作。
    if _scheduler_recovery_pending(payload):
        if classify_settlement and _only_deleted_cancellations(payload, owner_home):
            return "settling"
        return True
    runs = payload.get("runs")
    current = time.time()
    if isinstance(runs, dict):
        for run in runs.values():
            if not isinstance(run, dict):
                continue
            status = str(run.get("status") or "")
            if status in {"queued", "claimed", "running"}:
                return True
            if status == "waiting" and (run.get("cancel_requested_at") or _waiting_scheduler_run_needs_wake(
                owner_home, run, now=current, deadline_out=deadline_out
            )):
                return True
    from .scheduler.due_index import _earliest_due_at

    earliest = _earliest_due_at(payload, now=current)
    if 0 < earliest <= current:
        return True
    if earliest > current:
        _add_deadline(deadline_out, earliest)
    return False


# LLM: waiting运行若关联TaskLink已进入终态则立即唤醒收口；若仍为active则只投影低频复核deadline，避免每秒空转。
# 函数用途: 为冷重启或漏通知的终态waiting调度保留发现入口，同时不恢复正常等待期间的每秒唤醒。
def _waiting_scheduler_run_needs_wake(
    owner_home: Path,
    run: dict[str, object],
    *,
    now: float,
    deadline_out: list[float] | None,
) -> bool:
    run_id = str(run.get("run_id") or "").strip()
    if not run_id:
        return False
    status = _find_waiting_run_task_status(owner_home, run_id)
    if not status:
        return False
    if conversation_task_link_is_terminal(status):
        return True
    if status == "active":
        updated = _scheduler_timestamp(run.get("updated_at")) or now
        _add_deadline(deadline_out, max(updated + 60.0, now + 60.0))
    return False


# LLM: 按已知会话根顺序读取waiting关联TaskLink状态（复用_read_cached_task_status_fields缓存），不递归全盘。
# 函数用途: 兼容工作区与直连会话布局下的定时任务关联状态查询。
def _find_waiting_run_task_status(owner_home: Path, run_id: str) -> str:
    name = f"{run_id}.json"
    for rel in ("conversations/tasks", "data/conversations/tasks"):
        fields = _read_cached_task_status_fields(owner_home / rel / name)
        if fields is not None and fields[1]:
            return str(fields[1]).strip().lower()
    for folder in _conversation_task_link_dirs(owner_home / "workspace" / "runtime" / "workspaces") or ():
        fields = _read_cached_task_status_fields(folder / name)
        if fields is not None and fields[1]:
            return str(fields[1]).strip().lower()
    return ""


def _scheduler_timestamp(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


# 未完成 = 还需要被驱动:待派(PLANNING/PENDING)、在跑(RUNNING,重启后需判活回收)、
# 待解阻(BLOCKED,能力批复/续派通道)。终态与人为暂停(PAUSED)不算。
_UNFINISHED_RUN_STATUSES = frozenset({"PLANNING", "PENDING", "RUNNING", "BLOCKED"})
# PAUSED不在未完成集合中，因此暂停时不唤醒；也不是沉淀终态，必须留在live_names，
# 才能在>32条运行目录中原地恢复为RUNNING后立即发现，而不等待60秒历史复核。
_SETTLED_LEDGER_STATUSES = frozenset(
    {"DONE", "FAILED", "CANCELLED", "ABANDONED", "TIMEOUT", "CHANNEL_ERROR", "COMPLETED"}
)
# TaskRun原生终态与历史关闭别名；closed_at仍是独立关闭事实，不能据父AgentRun终态直接推定。
_TERMINAL_TASK_RUN_STATUSES = AGENT_RUN_TERMINAL_STATUSES | {"completed", "interrupted", "closed"}

# R1-03 发现层 repo 缓存：唤醒轮每 tick 调 unfinished_task_ids，每 tick 重建
# RuntimeRepository（schema 初始化开销）不可接受。按 db 文件 mtime_ns 失效——
# 外部写（settle/reclaim）后 mtime 变化，下次 tick 自动重建，读旧状态窗口 ≤ 1 tick。
# 发现层逐页走遍全部 owner，按 db 路径永久驻留会随历史 owner 数无界增长；按常驻 owner 槽 × 每 owner 会话槽做 LRU，
# 淘汰只多一次重开（库与数据不动）。
_RUNTIME_REPO_CACHE: OrderedDict[str, tuple[int, RuntimeRepository]] = OrderedDict()
_RUNTIME_REPO_CACHE_LOCK = threading.Lock()


def _runtime_repo_for_owner(owner_home: Path) -> RuntimeRepository | None:
    """owner home 对应的权威库实例（模块级缓存，按 mtime_ns 失效）。

    无 db 文件 → None（发现层 fail-open：无权威库时保持旧行为，不误杀）。
    """
    kept_files.release_readonly_probe(owner_home, scope="user")
    db_path = runtime_db_path(owner_home)
    try:
        mtime_ns = db_path.stat().st_mtime_ns
    except OSError:
        return None
    from .common import cache_capacity

    key = str(db_path)
    with _RUNTIME_REPO_CACHE_LOCK:
        cached = _RUNTIME_REPO_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns:
            _RUNTIME_REPO_CACHE.move_to_end(key)
            return cached[1]
    repo = RuntimeRepository(db_path)
    with _RUNTIME_REPO_CACHE_LOCK:
        _RUNTIME_REPO_CACHE[key] = (mtime_ns, repo)
        _RUNTIME_REPO_CACHE.move_to_end(key)
        while len(_RUNTIME_REPO_CACHE) > cache_capacity.resident_owners(1) * cache_capacity.owner_sessions(1):
            _RUNTIME_REPO_CACHE.popitem(last=False)
    return repo


def _main_run_row_for_task(repo: RuntimeRepository, task_id: str):
    """task 的 role='main' root AgentRun（终态/锁过滤的权威锚点）。

    SQL 与主链接线复用同一把尺（repository.main_agent_run_for_task，
    R1-03 补漏：续跑登记与发现层过滤必须看到同一棵 run 树）。
    取最新一条；无权威记录 → None（发现层不据此裁决，照旧驱动）。
    """
    return repo.main_agent_run_for_task(task_id)


# LLM: 现行根目录权威优先，兼容data布局；不经写repo，由SQLite管理旁文件及并发读锁。
# 函数用途: 为静止探针提供短时只读连接，读取期间权威变化或缺失时放弃静止证明。
@contextmanager
def _quiescent_probe_connection(
    owner_home: Path, *, deadline: float | None = None, database: Path | None = None,
):
    primary = runtime_db_path(owner_home)
    if (database is None or database == primary) and not owner_home.is_symlink() and not primary.is_symlink() and primary.is_file():
        in_probe, shared_conn = kept_files.current_readonly_probe_connection(owner_home, scope="user")
        if in_probe and shared_conn is not None:
            if shared_conn.in_transaction:
                shared_conn.execute("ROLLBACK")
            try:
                yield shared_conn
            finally:
                if shared_conn.in_transaction:
                    shared_conn.execute("ROLLBACK")
            return
    legacy = owner_home / "data" / "runtime.db"
    # 存量库探针除 SQLite 自身的文件围栏，还要覆盖选库前后根权威出现或更替的窗口。
    checking_legacy = database == legacy or (database is None and not primary.exists())
    witnesses = (primary, Path(f"{legacy}-wal")) if checking_legacy else ()
    before = tuple(_file_signature(path) for path in witnesses)
    with quiescent_sqlite_probe(owner_home, database or primary, deadline=deadline,
                                legacy=legacy if database is None else None) as conn:
        yield conn
    if witnesses and before != tuple(_file_signature(path) for path in witnesses):
        raise sqlite3.DatabaseError("runtime authority changed during legacy probe")


# LLM: 仅复用Runtime原静止判据；身份解析和全树查询在同一只读事务，不初始化schema或借用可写repo缓存。
# 函数用途: 确认BLOCKED子代理已静止且父任务已关闭或整树可结算；缺失、冲突或读错都保留唤醒。
def _blocked_subagent_is_quiescent(owner_home: Path, run_id: str, payload: dict[str, object]) -> bool:
    try:
        selected = str(payload.get("run_id") or run_id)
        with _quiescent_probe_connection(owner_home) as conn:
            if conn is None:
                return False
            conn.execute("BEGIN")
            run = conn.execute(
                "SELECT ar.*, aa.status AS attempt_status, aa.agent_run_id AS attempt_run_id FROM agent_runs ar "
                "LEFT JOIN agent_attempts aa ON aa.attempt_id = ar.current_attempt_id "
                "WHERE ar.run_id = ? OR ar.agent_run_id = ? ORDER BY (ar.run_id = ?) DESC LIMIT 1",
                (selected, selected, selected),
            ).fetchone()
            if run is None or not run["parent_agent_run_id"] or run["status"] not in {"created", *AGENT_RUN_TERMINAL_STATUSES}:
                return False
            if run["current_attempt_id"] and run["attempt_run_id"] != run["agent_run_id"]:
                return False
            if run["status"] not in AGENT_RUN_TERMINAL_STATUSES and run["attempt_status"] not in _QUIESCENT_ATTEMPT_STATUSES:
                return False
            attempts = conn.execute("SELECT status FROM agent_attempts WHERE agent_run_id = ?", (run["agent_run_id"],))
            if any(row["status"] not in _QUIESCENT_ATTEMPT_STATUSES for row in attempts):
                return False
            if conn.execute("SELECT 1 FROM resource_locks WHERE canonical_scope = ?", (exec_lock_scope(run["agent_run_id"]),)).fetchone():
                return False
            task = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (run["task_run_id"],)).fetchone()
            if task is None:
                return False
            task_ref = str(payload.get("root_task_id") or payload.get("task_id") or task["task_id"])
            # owner投影可用根run_id作task_id；仅接受同一TaskRun的根身份，不跨树猜父任务。
            if task_ref != task["task_id"] and conn.execute(
                "SELECT 1 FROM agent_runs WHERE task_run_id = ? AND parent_agent_run_id = '' AND run_id = ?",
                (run["task_run_id"], task_ref),
            ).fetchone() is None:
                return False
            if float(task["closed_at"] or 0) > 0 or task["status"] in _TERMINAL_TASK_RUN_STATUSES:
                return True
            agents = conn.execute(
                "SELECT ar.agent_run_id, ar.parent_agent_run_id, ar.status, aa.status AS attempt_status "
                "FROM agent_runs ar LEFT JOIN agent_attempts aa ON aa.attempt_id = ar.current_attempt_id "
                "WHERE ar.task_run_id = ?", (run["task_run_id"],),
            ).fetchall()
            return (sum(not row["parent_agent_run_id"] for row in agents) == 1
                    and _quiescent_nonterminal_agent_runs(conn, agents) is not None)
    except Exception:
        return False


# 每次发现最多检查5000个目录项；跨轮内存迭代器避免大目录反复从头扫描。
# owner 唤醒发现单次查询子代理投影时允许扫描的最大目录数。
_SUBAGENT_SCAN_MAX_DIRS = 5000


# LLM: 一次lstat同时给出原(mtime,size,ino)签名与解析缓存门所需stat；普通文件lstat即stat，仅链接才跟随复读保持原签名口径。
# 函数用途: 取agents页state/locator元数据；不存在返回("missing",)与None，其余读错抛给调用方既有失败回退。
def _subagent_file_status(path: Path) -> tuple[tuple[Any, ...], os.stat_result | None]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ("missing",), None
    if S_ISLNK(info.st_mode):
        return _file_signature(path), info
    return cache_stat_signature(info), info


# LLM: 签名与wake游标独立；仅本页读取state/locator并按分类同源规则选择目标，签入目标存在性，读错则拒绝缓存。
#   state/locator 正文经有界解析缓存（仅字段，不含结论）取得，指纹不符即按原 nofollow 入口重读；目标存在性每轮现stat。
# 函数用途: 为owner事实缓存生成有界agents读集签名，覆盖孤儿过滤实际依赖而不扫描目标目录内容。
def _subagent_page_signature(owner_home: Path, sources: _ProofSources | None = None) -> tuple[Any, ...]:
    from .subagents.services.persistence.locator_hygiene import (
        agent_projection_page,
        read_projection_object,
        select_projection_workspace,
        wake_projection_fields,
    )

    def read(path: Path) -> dict[str, Any]:
        return read_projection_object(path, optional=True)

    runs, complete, _positive = agent_projection_page(owner_home, _SUBAGENT_SCAN_MAX_DIRS, purpose="signature")
    records = []
    for run in runs:
        state_fp, state_info = _subagent_file_status(run / "state.json")
        locator_fp, locator_info = _subagent_file_status(run / "workspace_locator.json")
        payload = wake_projection_fields(run / "state.json", state_info, read)
        locator = wake_projection_fields(run / "workspace_locator.json", locator_info, read)
        workspace = select_projection_workspace(locator, payload)
        records.append((run.name, state_fp, locator_fp,
                        None if workspace is None else (str(workspace), _subagent_workspace_present(workspace))))
        if sources is not None:
            for path in (run / "state.json", run / "workspace_locator.json", *([] if workspace is None else [workspace])):
                sources.see(path)
    if sources is not None:
        sources.whole &= complete
    return _dir_own_signature(owner_home / "agents"), complete, tuple(records)


# LLM: 与孤儿过滤同尺，只有FileNotFound证明缺失；其他OSError传播给既有签名失败回退，不复用旧none结论。
# 函数用途: 为工作区选路签入存在性，不枚举目录内容或把不可判读误写成不存在。
def _subagent_workspace_present(workspace: Path) -> bool:
    try:
        workspace.stat()
    except FileNotFoundError:
        return False
    return True


# LLM: 仅明示缺失工作区且无runtime活跃行才可跳过；读错、未知和closeout均保原唤醒，不改任何状态。
# 函数用途: 识别已删除测试工作区留下的悬空投影，不将它们误作需要驱动的子代理。
def _subagent_projection_is_dangling_orphan(owner_home: Path, run_dir: Path, payload: dict[str, object]) -> bool:
    from .subagents.services.persistence.locator_hygiene import (
        projection_runtime_facts,
        projection_workspace_missing,
    )
    try:
        if payload.get("runtime_closeout_pending") or payload.get("run_id", run_dir.name) != run_dir.name:
            return False
        if not projection_workspace_missing(run_dir, payload):
            return False
        status, pending = projection_runtime_facts(owner_home, run_dir.name, payload)
        return not pending and (not status or status in AGENT_RUN_TERMINAL_STATUSES)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def _pending_owner_id(owner_home: Path) -> str:
    # 规范 owner 路径已由发现入口校验；独立工作区仍绑定到自己的 ORI。
    parts = owner_home.parts
    owner_id = owner_home.name
    if len(parts) >= 3 and parts[-3:-1] == ("owners", "local"):
        owner_id = "/".join(parts[-2:])
    elif len(parts) >= 5 and parts[-5:-3] == ("owners", "providers"):
        owner_id = "/".join(parts[-4:])
    return owner_id


def _owner_pending_index(owner_home: Path) -> OwnerReadIndex:
    return OwnerReadIndex(owner_home, owner_id=_pending_owner_id(owner_home))


def _agents_stamp(owner_home: Path):
    info = step_looks.entry_if_there(owner_home / "agents")
    return None if info is None else _real_folder_stamp(info)


def _pending_source_stamp(directory):
    target = Path(directory)
    if resolve_kept_dir_ref(target) is not None:
        return kept_files.probe_dir_generation(target, on_db_error=_DISCOVERY_DB_ERROR_HANDLER.get())
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    return _real_folder_stamp(info)


def _real_folder_stamp(info: os.stat_result) -> list[int]:
    if not S_ISDIR(info.st_mode):
        raise OSError("owner projection is not a directory")
    return list(_directory_metadata(info))


def _small_agent_inventory(owner_home, stamp):
    # 小目录保留即时工作区和状态重验；不可靠 link count 的平台只抽取固定窗口。
    maximum = 16
    if stamp[-1] > maximum + 2:
        return False
    return len(step_looks.names(owner_home / "agents", limit=maximum)) <= maximum


def _pending_subagent_signature(owner_home: Path, sources: _ProofSources | None = None) -> tuple:
    if sources is not None:
        sources.see(owner_home / "agents")
    stamp = _agents_stamp(owner_home)
    if stamp is None:
        return (None,)
    if _small_agent_inventory(owner_home, stamp):
        return _subagent_page_signature(owner_home, sources)
    if sources is not None:
        sources.whole = False  # 结论来自本人的登记库，不是这个文件夹里的文件
    index = _owner_pending_index(owner_home)
    receipt, pending, _ = index.pending_wake_summary()
    if not receipt or not receipt["complete"]:
        raise ValueError("subagent wake repair incomplete")
    changes = pending_projection_changes(owner_home, "wake")
    return (stamp, receipt["generation"], pending, tuple(changes.items()))


def _has_unfinished_subagent_run(owner_home: Path, *, deadline_out=None) -> bool:
    try:
        stamp = _agents_stamp(owner_home)
        if stamp is None:
            return False
        if _small_agent_inventory(owner_home, stamp):
            positive, exhausted = _probe_subagent_page(owner_home)
            return positive or not exhausted
        index = _owner_pending_index(owner_home)
        receipt, pending, next_due = index.pending_wake_summary()
        now = time.time()
        changes = pending_projection_changes(owner_home, "wake")
        if (receipt and receipt["complete"] and receipt["stamp"] == stamp
                and now < receipt["next_repair_at"] and not changes):
            _add_deadline(deadline_out, receipt["next_repair_at"])
            if next_due is not None:
                _add_deadline(deadline_out, next_due)
            if not pending or (next_due is not None and next_due > now):
                return False
            candidates = index.pending_subagent_references(_SUBAGENT_SCAN_MAX_DIRS + 1)
            if candidates is None or len(candidates) > _SUBAGENT_SCAN_MAX_DIRS:
                return True
            if any(_subagent_run_has_wake_fact(owner_home, owner_home / "agents" / ref)
                   for ref in candidates if ref and Path(ref).name == ref and ref not in {".", ".."}):
                return True
        return _repair_subagent_wake_page(owner_home, index, stamp, receipt, changes, now, deadline_out)
    except (OSError, ValueError, TypeError, KeyError):
        positive, exhausted = _probe_subagent_page(owner_home)
        return positive or not exhausted


def _repair_subagent_wake_page(owner_home, index, stamp, receipt, changes, now, deadlines):
    # 外层事实缓存可能复核同一 owner；修复已占用本拍时只保守返回，不再推进第二片。
    if _WAKE_REPAIR_TICK.get() is True:
        return True
    # 同进程更新只核对相关 run；跨进程写入无提示，按固定时间轮转目录游标。
    patch = (changes and receipt and receipt["complete"] and receipt["stamp"] == stamp
             and now < receipt["next_repair_at"] and "" not in changes)
    if patch:
        next_receipt = dict(receipt)
        names = ()
    else:
        resume = receipt and not receipt["complete"] and receipt["stamp"] == stamp and "" not in changes
        next_receipt = dict(receipt) if resume else {
            "generation": secrets.token_hex(16), "stamp": stamp, "cursor": {},
            "coverage": "partial", "complete": False, "rebuilt_at": 0.0, "visited": 0, "backlog": 1,
        }
        names, cursor, complete = directory_page(
            owner_home, ("agents",), next_receipt["cursor"], _SUBAGENT_SCAN_MAX_DIRS, require_dir_fd=False,
        )
        next_receipt.update(cursor={} if complete else cursor, complete=complete,
                            coverage="complete" if complete else "partial", backlog=int(not complete),
                            visited=next_receipt["visited"] + cursor.get("last_scanned", 0))
        if complete:
            next_receipt.update(rebuilt_at=now, next_repair_at=now + _HISTORY_REVERIFY_SECONDS)
    references, rows = [], []
    for ref in dict.fromkeys((*names, *changes)):
        if not ref or Path(ref).name != ref:
            continue
        run_dir = owner_home / "agents" / ref
        references.append(ref)
        if not run_dir.is_symlink() and run_dir.is_dir():
            thread_id = _subagent_run_has_wake_fact(owner_home, run_dir, include_thread=True)
            if thread_id is not None:
                rows.append((thread_id, "subagent", None, ref))
    # 外部换代中不能发表完整结果；下拍沿新目录重启核对。
    if stamp != _agents_stamp(owner_home):
        return True
    if _WAKE_REPAIR_TICK.get() is False:
        _WAKE_REPAIR_TICK.set(True)
    if not index.write_pending_wakes(receipt, next_receipt, references, rows):
        positive, exhausted = _probe_subagent_page(owner_home)
        return positive or not exhausted
    acknowledge_pending_projection_changes(owner_home, "wake", changes)
    if not next_receipt["complete"]:
        return True
    _add_deadline(deadlines, next_receipt["next_repair_at"])
    verified, pending, _ = index.pending_wake_summary()
    return verified != next_receipt or pending or bool(pending_projection_changes(owner_home, "wake"))


# 规划线程只需是否有信号和最近期限。规划、冷发现和退役共用完整证据，分页中间态不是空闲证明。
@dataclass(frozen=True)
class _PlannerSchedule:
    stamp: tuple
    log: tuple | None
    expires: float
    source: int = 0
    page: dict = field(default_factory=dict)
    pending: bool = False
    due: float | None = None
    backoff: float | None = None


_PLANNER_SCHEDULES: OrderedDict[tuple, _PlannerSchedule] = OrderedDict()


# LLM: 这里只问"变了没有"，不读内容：库里的来源看代次，磁盘上的目录看它自己那一条信息。上级目录被换成链接，最多让
#   代次对不上而重读；真正读内容的地方仍逐级核对路径，所以这里不再逐级打开父目录。
# 函数用途: 一处来源现在的代次；没有这个来源是 None，不是目录就拒绝当作空闲的证据。
def _schedule_stamp(home, part):
    target = Path(home).joinpath(*part)
    if resolve_kept_dir_ref(target) is not None:
        generation = kept_files.probe_dir_generation(target)
        return None if generation is None else tuple(generation)
    info = step_looks.entry_if_there(target)
    if info is None:
        return None
    # absent: only Windows stat results carry file attributes
    if not S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise nofollow_fs.NoFollowPathError("unverified schedule directory")
    return _directory_metadata(info)


# LLM: 库的日志文件和上次取证时一模一样、而且上次看的时候已经放稳（没放稳的戳不留），已经搬进库的来源代次就没变，
#   沿用上次的，不再打开库问。还在磁盘上的来源照旧每次看：往那里写不动库。
# 函数用途: 取一次证：各来源的代次、本进程的改动序号，连同取证前库的戳（没放稳是 None）。
def _schedule_evidence(home, root, parts, known=None):
    # 尝试账排在唤醒和策略之后，不改来源下标。拒读不是空目录。
    sources = (*parts, (*parts[0][:-1], "attempts"))
    log = _kept_db_family_stamp(kept_files.db_path_for_root(home, "user"))
    quiet = known is not None and known.log is not None and known.log == log
    stamps = tuple(
        known.stamp[0][index] if quiet and _same_schedule_directory(home.joinpath(*part), known.stamp[0][index])
        else _schedule_stamp(home, part)
        for index, part in enumerate(sources)
    )
    return (stamps, pending_schedule_stamp(root)), log if _kept_stamp_trustworthy(log) else None


# 已核对同代库，含尚未接管的类。只剩旧目录可能有新记录，目录缺失也须查新建。
def _same_schedule_directory(path, saved):
    disk = saved[4:] if saved is not None and len(saved) == 10 else saved
    if disk is None or disk[0] == -1:
        return step_looks.entry(path) is None
    # 旧目录戳还在保护期内，即使相同也得完整核验，省去这次预读。
    if not _directory_stamp_trusted(disk):
        return False
    info = step_looks.entry(path)
    return info is not None and S_ISDIR(info.st_mode) and disk == _directory_metadata(info)


def _schedule_view(pending, due, backoff, now):
    # 尝试账退避中的唤醒到点前只给到点时刻（同进度策略），到点起按待处理信号算，不靠重建快照翻转。
    if backoff is not None:
        if backoff <= now:
            return True, due
        due = backoff if due is None else min(due, backoff)
    return pending, due


def _schedule_row(home, part, name, value, pending, due, backoff, now):
    if part[-1] != "progress_policies":
        signal = WakeSignal.from_dict(value)
        if signal.status != "pending":
            return pending, due, backoff
        moment = _wake_backoff_due(
            _read_wake_attempt(home, (*part[:-1], "attempts", name)), signal.wake_signal_id, now)
        if moment is None:
            return True, due, backoff
        return pending, due, moment if backoff is None else min(backoff, moment)
    policy = ProgressPolicy.from_dict(value)
    if not policy.enabled:
        return pending, due, backoff
    moment = float(policy.next_due_at)
    if not math.isfinite(moment):
        raise ValueError("invalid progress deadline")
    return pending, min(due, moment) if due is not None else moment, backoff


def _planner_schedule(key, home, root, parts, deadline, advance):
    if time.monotonic() >= deadline:
        return False, False, None
    with _OWNER_FACT_LOCK:
        known = _PLANNER_SCHEDULES.get(key)
    stamp, log = _schedule_evidence(home, root, parts, known)
    now = time.monotonic()
    with _OWNER_FACT_LOCK:
        previous = _PLANNER_SCHEDULES.get(key)
        if previous is not None and (previous.stamp != stamp or now >= previous.expires):
            del _PLANNER_SCHEDULES[key]
            previous = None
        if previous is not None:
            if previous.log != log:
                # 库变过，这些来源没变：换上这次的戳，下一拍又可以不开库。
                previous = _PLANNER_SCHEDULES[key] = replace(previous, log=log)
            _PLANNER_SCHEDULES.move_to_end(key)
            if previous.source == len(parts):
                return (True, *_schedule_view(previous.pending, previous.due, previous.backoff, time.time()))
    if not advance:
        # 冷发现和退役只复用热快照；缺证时各自已有带预算和游标的权威读取。
        return False, False, None

    memo = previous or _PlannerSchedule(stamp, log, now + _HISTORY_REVERIFY_SECONDS)
    source, page, pending, due, backoff = memo.source, memo.page, memo.pending, memo.due, memo.backoff
    wall = time.time()
    while source < len(parts) and time.monotonic() < deadline:
        part = parts[source]
        if stamp[0][source] is not None:
            page = _directory_cursor_next(home, part, page, 16)
            for index, name in enumerate(page["pending"]):
                if time.monotonic() >= deadline:
                    page = {**page, "pending": page["pending"][index:]}
                    break
                if not name.startswith(".") and name.endswith(".json"):
                    entry_path = home.joinpath(*part, name)
                    if nofollow_fs._supports_dir_fd() or resolve_kept_path(entry_path) is not None:
                        value = _wake_source_json(entry_path, home)
                    else:
                        snapshot = nofollow_fs.read_bytes_snapshot_beneath(
                            home, (*part, name), max_bytes=STORAGE_LANE_SLICE_BYTES,
                        )
                        if snapshot is None:
                            raise FileNotFoundError(name)
                        value = json.loads(snapshot.content.decode("utf-8"))
                    pending, due, backoff = _schedule_row(home, part, name, value, pending, due, backoff, wall)
            else:
                page = {**page, "pending": []}
            if page["pending"] or not page["eof"]:
                break
        source, page = source + 1, {}
    verified = stamp == _schedule_evidence(home, root, parts)[0]
    with _OWNER_FACT_LOCK:
        # 读期间被刷新或失效时不能用旧页覆盖新证据。
        if _PLANNER_SCHEDULES.get(key) is not previous:
            return False, False, None
        if not verified:
            _PLANNER_SCHEDULES.pop(key, None)
            return False, False, None
        _PLANNER_SCHEDULES[key] = _PlannerSchedule(stamp, log, memo.expires, source, page, pending, due, backoff)
        _PLANNER_SCHEDULES.move_to_end(key)
        if len(_PLANNER_SCHEDULES) > min(_FACT_MAX_ENTRY_COUNT, MAX_SCHEDULE_ROOT_COUNT):
            _PLANNER_SCHEDULES.popitem(last=False)
    return (True, *_schedule_view(pending, due, backoff, time.time())) if source == len(parts) else (False, False, None)


# 函数用途: 快速复核和完整分页共用同一组日程来源。
def _schedule_sources():
    return (("wake_queue", "urgent"), ("wake_queue", "normal"), ("progress_policies",))


# 函数用途: 库和进程内代次未动时，只核对上次空日程覆盖的旧目录，保留原重验期限。
def owner_schedule_still_empty(home, owner_id, root, log):
    key = (home.absolute(), owner_id, root.absolute())
    with _OWNER_FACT_LOCK:
        known = _PLANNER_SCHEDULES.get(key)
    sources = _schedule_sources()
    if (known is None or log is None or log != known.log or known.source != len(sources)
            or known.pending or known.backoff is not None or known.due is not None
            or time.monotonic() >= known.expires or known.stamp[1] != pending_schedule_stamp(root)):
        return False
    paths = (root.joinpath(*part) for part in (*sources, (*sources[0][:-1], "attempts")))
    return all(_same_schedule_directory(path, saved) for path, saved in zip(paths, known.stamp[0], strict=True))


def owner_wake_schedule(owner_home, owner_id, store_root, *, planner_deadline=None, advance=True):
    """仅以覆盖完整的会话队列缩短规划；原消费入口继续验证信号资格。"""
    owner_home, store_root = Path(owner_home), Path(store_root)
    key = (owner_home.absolute(), owner_id, store_root.absolute())
    sources = _schedule_sources()
    try:
        relative = store_root.relative_to(owner_home)
        if ".." in relative.parts:
            return False, False, None
        parts = tuple(relative.parts + source for source in sources)
        if planner_deadline is None:
            planner_deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
        with kept_files.readonly_probe_scope(owner_home, scope="user", deadline=planner_deadline):
            return _planner_schedule(key, owner_home, store_root, parts, planner_deadline, advance)
    except (AttributeError, OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError, sqlite3.Error):
        with _OWNER_FACT_LOCK:
            _PLANNER_SCHEDULES.pop(key, None)
        return False, False, None


# LLM: 与唤醒车道 _wake_attempt_waits 同一判据的只读投影：尝试账在时间退避内（无环境暂停、无在途）才算未到点；
#   没账、坏账、账与信号对不上、在途或已到点一律按现在可处理返回 None，宁可多唤醒，不丢唤醒。
# 函数用途: 取一条待处理唤醒在尝试账里仍未到的下次可试时刻。
def _wake_backoff_due(ledger, wake_signal_id, now) -> float | None:
    from .conversation.wake_poison import WakePoisonState

    if not isinstance(ledger, dict) or ledger.get("wake_signal_id") != wake_signal_id or ledger.get("in_flight"):
        return None
    try:
        state = WakePoisonState.from_dict(ledger.get("state") or {})
    except (TypeError, ValueError):
        return None
    if state.environment_pause_reason or not now < state.next_attempt_at:
        return None
    return state.next_attempt_at


# 函数用途: 读唤醒队列旁的尝试账（wake_queue/attempts/<唤醒>.json）；没有或读不出返回 None，按可处理对待。
def _read_wake_attempt(home, parts):
    try:
        raw = read_text_beneath(home, parts)
        return json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return None


# 函数用途: 发现兜底按尝试账判断这条唤醒是否仍在退避：在退避内登记到点时刻并返回 True，本轮不算待处理。
def _wake_backoff_waits(owner_home, path, deadline_out) -> bool:
    home = Path(owner_home)
    try:
        parts = path.parent.parent.joinpath("attempts", path.name).relative_to(home).parts
    except ValueError:
        return False
    due = _wake_backoff_due(_read_wake_attempt(home, parts), path.stem, time.time())
    if due is None:
        return False
    _add_deadline(deadline_out, due)
    return True


# LLM: 用同锁观察回调把正事实绑定分页游标；读取错误不伪造穷尽，不再在发现层单独聚合或淘汰正事实。
# 函数用途: 按原runtime和closeout判据有界检查投影，返回整轮正事实与本页穷尽标志。
def _probe_subagent_page(owner_home: Path) -> tuple[bool, bool]:
    """owner 名下在册子代理 run 是否有未完成的(agents/<run-id>/state.json 的 status)。

    ``owner_home/agents`` 是 owner 级全局投影，不是 SubAgentManager 的工作区。
    权威任务记录会分布在 workspace runtime 下，而这个投影专门用来让
    owner 级扫描不用猜每个 workspace slug。

    除"未完成状态"外，``runtime_closeout_pending`` 同样是硬事实：runner 终态收口写库失败、
    或收口后父级通知前中断时，run/task 都已是终态、且还没有 wake 信号，如果这里不认它，
    Gateway 的 reconcile 车道就不会来推进这条待重试事实，恢复链永远跑不到。
    每轮最多检查固定预算目录项，超大目录跨轮续扫，坏文件跳过。"""
    from .subagents.services.persistence.locator_hygiene import agent_projection_page

    try:
        _runs, exhausted, positive = agent_projection_page(
            owner_home, _SUBAGENT_SCAN_MAX_DIRS, purpose="wake",
            observe=lambda run: _subagent_run_has_wake_fact(owner_home, run),
        )
    except OSError:
        return False, False
    return positive, exhausted


# 函数用途: 唤醒判定按原口径现读 state.json 并要求 JSON 对象；仅在解析缓存未命中或不可信时调用。
def _read_wake_state(path: Path) -> dict[str, Any]:
    payload = json.loads(read_private_text(path))
    if not isinstance(payload, dict):
        raise ValueError("state.json is not a JSON object")
    return payload


# LLM: 保持原单投影closeout优先、孤儿过滤与runtime终态/静止判据；只读，不将读取失败当新活跃事实。
#   只复用指纹一致的解析字段，结论每轮按字段现判；BLOCKED/RUNNING 的 runtime 库与孤儿目标检查照旧每轮执行。
# 函数用途: 为分页器观察一个真实运行目录是否存在需驱动的子代理事实。
def _subagent_run_has_wake_fact(
    owner_home: Path, run_dir: Path, *, include_thread=False,
) -> bool | str | None:
    from .subagents.services.persistence.locator_hygiene import (
        projection_runtime_facts,
        read_projection_object,
        wake_projection_fields,
    )

    missing = None if include_thread else False
    state = run_dir / "state.json"
    try:
        info = os.lstat(state)
        if include_thread:
            payload = read_projection_object(state)
        else:
            payload = wake_projection_fields(state, info, _read_wake_state)
    except FileNotFoundError:
        # absent: 没有状态文件的目录没有可唤醒的事实；它的出现由读源签名盯着，不必每轮重读。
        return missing
    except (OSError, UnicodeError, ValueError):
        _FACTS_UNSETTLED.set(True)
        return missing
    if bool(payload.get("runtime_closeout_pending")):
        return str(payload.get("thread_id") or payload.get("conversation_thread_id") or "") if include_thread else True
    status = str(payload.get("status") or "").strip().upper()
    if status not in _UNFINISHED_RUN_STATUSES or _subagent_projection_is_dangling_orphan(owner_home, run_dir, payload):
        return missing
    if status in {"PLANNING", "PENDING", "RUNNING"}:
        try:
            runtime_status, pending = projection_runtime_facts(owner_home, run_dir.name, payload)
            if not pending and runtime_status in AGENT_RUN_TERMINAL_STATUSES:
                return missing
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pass
    if status == "BLOCKED" and _blocked_subagent_is_quiescent(owner_home, run_dir.name, payload):
        return missing
    return str(payload.get("thread_id") or payload.get("conversation_thread_id") or "") if include_thread else True


# LLM: 与 _subagent_run_has_wake_fact 互补的只读预筛：投影仍 RUNNING（不是收口待重放）、目标工作区仍在、运行账已是终态且
#   无待消费闹钟——唤醒规则有意不把这种形态当活（owner 不进硬登记、也不常驻），它却仍占着 owner 子代理名额。
#   静默只按投影 updated_at 预判，不比创建锁内的权威证明更严；读错不当候选，下一轮重读。
# 函数用途: 判定一个投影目录是否是 Gateway 孤儿回收的候选。
def _subagent_run_is_orphan_candidate(owner_home: Path, run_dir: Path, *, now: float, stale_after_seconds: float) -> bool:
    from .subagents.services.persistence.locator_hygiene import (
        projection_runtime_facts,
        read_projection_object,
        wake_projection_fields,
    )

    state = run_dir / "state.json"
    try:
        payload = wake_projection_fields(state, os.lstat(state), _read_wake_state)
        if payload.get("runtime_closeout_pending") or str(payload.get("status") or "").strip().upper() != "RUNNING":
            return False
        if _subagent_projection_is_dangling_orphan(owner_home, run_dir, payload):
            return False
        runtime_status, pending = projection_runtime_facts(owner_home, run_dir.name, payload)
        if pending or runtime_status not in AGENT_RUN_TERMINAL_STATUSES:
            return False
        updated_at = float(read_projection_object(state).get("updated_at") or 0.0)
    except (OSError, UnicodeError, ValueError, TypeError, sqlite3.Error):
        return False
    return now - updated_at >= stale_after_seconds


def owner_needs_orphan_probe(home: Path, *, deadline: float) -> bool:
    """启动或冷兜底预筛，不租用实例。两本运行账（规范库与存量 data 库）各自核义务，
    子代理投影只认未终态、可重试失败或收口待办；读不出、超时都按需要探测。"""
    try:
        for db in runtime_evidence_paths(home):
            # 新建的空规范库不能遮蔽存量库里的未结运行：逐库精确打开，不走缺省回退。
            with _quiescent_probe_connection(home, deadline=deadline, database=db) as conn:
                if conn is None or has_orphan_obligations(conn):
                    return True
        return _agent_projections_need_orphan_probe(home, deadline=deadline)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return True


def _agent_projections_need_orphan_probe(home: Path, *, deadline: float) -> bool:
    from .subagents.models import SUBAGENT_RETRYABLE_FAILURE_STATUSES, SUBAGENT_TERMINAL_STATUSES
    from .subagents.services.persistence.locator_hygiene import read_projection_object

    if _agents_stamp(home) is None:
        return False
    with os.scandir(home / "agents") as entries:
        for entry in entries:
            # 归档 jsonl、索引和锁文件不是运行投影；历史 DONE 等终态目录不触发租用。
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            if time.monotonic() >= deadline:
                return True
            payload = read_projection_object(Path(entry.path) / "state.json", optional=True)
            status = str(payload.get("status") or "").strip().upper()
            if (not status or status not in SUBAGENT_TERMINAL_STATUSES or payload.get("runtime_closeout_pending")
                    or status in SUBAGENT_RETRYABLE_FAILURE_STATUSES):
                return True
    return False


# 函数用途: 有界核对一个 owner 的子代理投影里是否有孤儿回收候选；超大目录沿原分页预算跨轮续扫，只报已见到的候选。
def _owner_has_orphaned_subagent_run(owner_home: Path, *, stale_after_seconds: float) -> bool:
    from .subagents.services.persistence.locator_hygiene import agent_projection_page

    now = time.time()
    try:
        _runs, _exhausted, positive = agent_projection_page(
            owner_home, _SUBAGENT_SCAN_MAX_DIRS, purpose="orphan",
            observe=lambda run: _subagent_run_is_orphan_candidate(
                owner_home, run, now=now, stale_after_seconds=stale_after_seconds),
        )
    except OSError:
        return False
    return positive


# 任务状态指纹缓存的最大条目数上限。
_TASK_STATUS_CACHE_MAX_ENTRIES_COUNT = 131072
# 任务状态指纹缓存的分片数量（2 的幂，用于降低多核锁竞争）。
_TASK_STATUS_CACHE_SHARDS_COUNT = 16
# 任务状态指纹缓存占进程受限缓存总预算的百分比。
_TASK_STATUS_CACHE_BUDGET_PERCENT = 20
# 任务状态指纹缓存的字节预算下限（16 MiB）。
_TASK_STATUS_CACHE_MIN_BYTES = 16 * 1024 * 1024
# 任务状态指纹缓存的字节预算上限（256 MiB）。
_TASK_STATUS_CACHE_MAX_BYTES = 256 * 1024 * 1024
# 任务状态指纹单条缓存项的固定开销估算（字节）。
_TASK_STATUS_CACHE_ENTRY_OVERHEAD_BYTES = 128
_TASK_STATUS_CACHE = ShardedByteBudgetCache(
    "task_status",
    shard_count=_TASK_STATUS_CACHE_SHARDS_COUNT,
    max_entries=lambda: _TASK_STATUS_CACHE_MAX_ENTRIES_COUNT,
    max_bytes=lambda: derived_cache_budget_bytes(
        _TASK_STATUS_CACHE_BUDGET_PERCENT / 100.0,
        floor_bytes=_TASK_STATUS_CACHE_MIN_BYTES,
        ceiling_bytes=_TASK_STATUS_CACHE_MAX_BYTES,
    ),
)

# 历史状态只复用60秒，任意手动原地改写不会永久隐形；原子链接替换由目录fp立即失效。
_HISTORY_REVERIFY_SECONDS = 60.0
# 平铺目录唤醒扫描在高频轮询下复核目录状态的最小间隔。
_FLAT_REVERIFY_SECONDS = 1.0
# 唤醒目录扫描缓存允许保留的最大目录条目数。
_DIRECTORY_CACHE_MAX_ENTRIES = 4096
_DIRECTORY_SCAN_LOCK = threading.RLock()
_directory_cache_eviction_epoch = 0
_LEDGER_DATE_DIR_CACHE: OrderedDict[str, _DirectoryProjection] = OrderedDict()
# 最后一个关联关闭时按本户回收日期投影；成员与既有日期 LRU 一起发表、一起逐出。
_LEDGER_DATES_BY_OWNER: dict[Path, set[str]] = {}
_FACT_DIRECTORY_CACHE: OrderedDict[str, _DirectoryProjection] = OrderedDict()


@dataclass(frozen=True)
class _DirectoryProjection:
    """锁内发布的只读投影；任务目录只保留需观察的记录，平层文件保留签名元数据。"""

    dir_fp: tuple[int, ...]
    run_names: tuple[str, ...]
    records: dict[str, tuple[Any, ...]]
    live_names: tuple[str, ...]
    active_rows: tuple[tuple[str, str, Path], ...]
    statuses: dict[str, frozenset[str]]
    signature: tuple[Any, ...]  # 根路径、目录指纹、源条目总数；平层签名另附内容指纹摘要。
    verified_at: float
    terminal_links_verified: bool
    watched_ids: frozenset[str] = frozenset()
    recent_until_ns: int = 0


# LLM: ctime补足恢复mtime的原子替换；目录不可读仍由扫描层分别处理缺失和错误。
# 函数用途: 读取目录的完整结构指纹，不读取目录中每个文件。
def _directory_fp(root: Path) -> tuple[int, ...]:
    try:
        st = root.stat()
    except FileNotFoundError:
        return ()
    return _directory_metadata(st)


# LLM: DirEntry类型信息来自目录枚举；仅在目录指纹变化时重枚举运行名或匹配文件名。
# 函数用途: 按模式取排序后的条目名，lock等非匹配文件不构造Path也不stat。
def _scan_names(root: Path, mode: str, pattern: str) -> tuple[str, ...]:
    try:
        with os.scandir(root) as entries:
            names = tuple(sorted(
                entry.name for entry in entries
                if (entry.is_dir() if mode == "ledger" else fnmatchcase(entry.name, pattern))
            ))
        # 小关联目录保留既有glob错误边界，避免将列不全误认作无关联；大目录完全绕过glob。
        if mode == "link" and len(names) <= 32:
            return tuple(sorted(path.name for path in root.glob(pattern)))
        return names
    except FileNotFoundError:
        return ()


# LLM: 账本状态位于固定叶子，链接与平层签名条目直接位于目录内。
# 函数用途: 将缓存的条目名转换成扫描对象，不做路径resolve。
def _scan_entry_path(root: Path, name: str, mode: str) -> Path:
    return root / name / "work" / "state.json" if mode == "ledger" else root / name


# LLM: 状态解析与现有_TASK_STATUS_CACHE同源；读期间变更的状态不允许成为稳定终态。
# 函数用途: 一次stat读取状态与物理指纹，缺失或竞态返回需下轮重查的投影。
def _directory_record(path: Path, mode: str, previous=None, *, link_hint=False) -> tuple[Any, ...]:
    try:
        st = path.stat() if mode == "flat" else path.lstat()
    except OSError:
        return None, None
    fp = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if mode == "flat":
        return fp, None
    if previous is not None and previous[0] == fp:
        return previous
    # 关联字段已有目录投影；不同于账本，无需为同一活跃任务再占一个全局缓存键。
    fields, verified = _read_task_status_fields_verified(
        path, stat_result=st, cache_active=mode == "ledger", link_hint=link_hint,
    )
    if not verified:
        return None, fields
    return fp, fields


def _refresh_task_projection(root, mode, pattern, cached, watched_ids):
    """未变化的目录只复核待观察文件。新增在册 ID 后查一次历史账本，不等待日期目录变化。"""
    fp, now, now_ns = _directory_fp(root), time.monotonic(), time.time_ns()
    full = (cached is None or cached.dir_fp != fp or cached.signature[2] <= 32
            or now - cached.verified_at >= _HISTORY_REVERIFY_SECONDS
            or now_ns <= cached.recent_until_ns or not watched_ids.issubset(cached.watched_ids))
    names = _scan_names(root, mode, pattern) if full else cached.live_names
    records, statuses, active = {}, {}, []
    recent_until = 0
    for name in names:
        path = _scan_entry_path(root, name, mode)
        previous = cached.records.get(name) if cached is not None else None
        if mode == "link":
            record = _directory_record(path, mode, previous, link_hint=True)
        else:
            record = _directory_record(path, mode) if previous is None else _directory_record(path, mode, previous)
        file_fp, fields = record
        if file_fp is not None and fields is not None:
            task, status = fields[:2]
            terminal = (status.upper() in _SETTLED_LEDGER_STATUSES if mode == "ledger"
                        else conversation_task_link_is_terminal(status))
            # 可按规范名精确取出的终态关联不入表；非规范标识仍参与原有冲突判定。
            if terminal and (task not in watched_ids if mode == "ledger" else task == Path(name).stem):
                # 沿用原有 5 秒新近复核窗口，只留下目录级时间，不保留逐任务记录。
                recent_until = max(recent_until, file_fp[2] + 5_000_000_000)
                continue
        records[name] = record
        if fields is not None and fields[0]:
            task, status = fields[:2]
            if mode == "link":
                statuses.setdefault(task, set()).add(status.lower())
            if (status.upper() in _UNFINISHED_RUN_STATUSES if mode == "ledger"
                    else status.lower() == THREAD_TASK_LINK_ACTIVE_STATUS):
                active.append((task, status, path))
    if not full and records == cached.records and watched_ids == cached.watched_ids:
        return cached
    live = tuple(records)
    count = len(names) if full else cached.signature[2]
    return _DirectoryProjection(fp, live, records, live, tuple(active),
                                {task: frozenset(value) for task, value in statuses.items()},
                                (str(root), fp, count), now if full else cached.verified_at,
                                mode == "link" and not live and recent_until < now_ns,
                                watched_ids, recent_until)


def _directory_scan(root: Path, mode: str, pattern: str = "*.json", *, watched_ids=frozenset()) -> _DirectoryProjection:
    global _directory_cache_eviction_epoch

    cache = _LEDGER_DATE_DIR_CACHE if mode == "ledger" else _FACT_DIRECTORY_CACHE
    key = str(root) if mode == "ledger" else f"{root}:{mode}:{pattern}"
    with _DIRECTORY_SCAN_LOCK:
        cached = cache.get(key)
        eviction_epoch = _directory_cache_eviction_epoch
    projection = _refresh_directory_projection(root, mode, (pattern, watched_ids), cached)
    dropped = []
    with _DIRECTORY_SCAN_LOCK:
        current = cache.get(key)
        # 相同父目录指纹无法证明嵌套状态一致。以发布对象为代次，冷读还须防逐出后重现空槽。
        if current is not cached or (cached is None and eviction_epoch != _directory_cache_eviction_epoch):
            if current is not None:
                cache.move_to_end(key)
                return current
            return projection
        if mode == "ledger" and cached is None:
            _LEDGER_DATES_BY_OWNER.setdefault(root.parent.parent, set()).add(key)
        cache[key] = projection
        cache.move_to_end(key)
        while len(cache) > _DIRECTORY_CACHE_MAX_ENTRIES:
            evicted, old = cache.popitem(last=False)
            if mode == "ledger":
                date = Path(evicted)
                owner = date.parent.parent
                dates = _LEDGER_DATES_BY_OWNER[owner]
                dates.remove(evicted)
                if not dates:
                    del _LEDGER_DATES_BY_OWNER[owner]
                dropped.append((date, old))
            _directory_cache_eviction_epoch += 1
    _drop_ledger_fields(dropped)
    return projection


def _drop_ledger_fields(dropped):
    for date, projection in dropped:
        for name in projection.records:
            _TASK_STATUS_CACHE.pop(str(_scan_entry_path(date, name, "ledger")), None)


def _forget_idle_ledger(owner_home):
    global _directory_cache_eviction_epoch
    with _DIRECTORY_SCAN_LOCK:
        dates = _LEDGER_DATES_BY_OWNER.pop(owner_home, ())
        dropped = [(Path(key), _LEDGER_DATE_DIR_CACHE.pop(key)) for key in dates]
        if dropped:
            _directory_cache_eviction_epoch += 1
    _drop_ledger_fields(dropped)


def _refresh_directory_projection(root, mode, selection, cached):
    pattern, watched_ids = selection
    if mode != "flat":
        return _refresh_task_projection(root, mode, pattern, cached, watched_ids)
    # 平层签名与任务状态不同：保留各文件的元数据才能复算既有签名，不读取其正文。
    fp, now = _directory_fp(root), time.monotonic()
    same_dir = cached is not None and cached.dir_fp == fp
    full = not same_dir or len(cached.run_names) <= 64 or now - cached.verified_at >= _FLAT_REVERIFY_SECONDS
    names = _scan_names(root, mode, pattern) if full else cached.run_names
    updates = {}
    for name in (names if full else cached.live_names):
        record = _directory_record(_scan_entry_path(root, name, mode), mode)
        if cached is None or cached.records.get(name) != record:
            updates[name] = record
    if same_dir and not updates and not full:
        return cached
    records = {name: updates.get(name, cached.records.get(name)) for name in names} if cached else updates
    now_ns = time.time_ns()
    recent = set(sorted(names, key=lambda name: (records[name][0] or (0, 0, 0, 0))[2], reverse=True)[:32])
    live = tuple(name for name in names if name in recent
                 or records[name][0] is None or now_ns - records[name][0][2] <= 60_000_000_000)
    blob = repr(tuple((name, records[name][0]) for name in names)).encode("utf-8", "surrogatepass")
    signature = (str(root), fp, len(names), hashlib.blake2b(blob, digest_size=16).hexdigest())
    return _DirectoryProjection(fp, names, records, live, (), {}, signature,
                                time.monotonic() if full else cached.verified_at, False)


def _legacy_link_day(created_at: object) -> str | None:
    if type(created_at) not in (int, float) or created_at <= 0:
        return None
    try:
        return datetime.fromtimestamp(created_at, timezone.utc).date().isoformat()
    # absent: 旧关联日期提示缺失或不可表示只意味着不能缩小搜索，不否定任务存在。
    except (OSError, OverflowError, ValueError):
        return None


def _legacy_wake_ids(home: Path, links: dict[str, str | None]) -> set[str]:
    """1208 的时间只定优先查找日期，仍须实际读到同 task ID 的活跃账本。"""
    by_day: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    found: set[str] = set()
    examined: dict[Path, set[str]] = {}
    roots = (home / "runs", home / "tasks")
    for task_id, day in links.items():
        if day is None:
            unresolved.add(task_id)
        else:
            by_day.setdefault(day, set()).add(task_id)

    def scan(directory, task_ids):
        proof = examined.setdefault(directory, set())
        if task_ids <= proof:
            return set()
        proof.update(task_ids)
        projection = _directory_scan(directory, "ledger", watched_ids=frozenset(proof))
        return {row[0] for row in projection.active_rows if row[0] in task_ids}

    for day, ids in by_day.items():
        pending = ids.copy()
        for root in roots:
            matched = scan(root / day, pending | unresolved)
            found.update(matched)
            unresolved.difference_update(matched)
            pending.difference_update(matched)
            if not pending:
                break
        unresolved.update(pending)

    if unresolved:
        for root in roots:
            for day in _scan_names(root, "ledger", ""):
                matched = scan(root / day, unresolved)
                found.update(matched)
                unresolved.difference_update(matched)
                if not unresolved:
                    return found
    return found


def _remembered_legacy_paths(home: Path, task_ids: dict[str, str | None]) -> dict[str, str]:
    """已见到的活跃旧账本仍须点查；不要因同日新建新版目录就抛弃其既有定位。"""
    with _DIRECTORY_SCAN_LOCK:
        scans = tuple(_LEDGER_DATE_DIR_CACHE[key] for key in _LEDGER_DATES_BY_OWNER.get(home, ()))
    return {
        task_id: str(state.parent.parent.relative_to(home))
        for scan in scans for task_id, _, state in scan.active_rows if task_id in task_ids
    }


def _located_wake_ids(home: Path, paths: Iterable[tuple[str, str]]) -> set[str]:
    """已核实定位直接定状态；只有真正缺失的状态才重找本户账本。"""
    from .conversation.task_locator import _read_candidate
    from .user_space.home_indexes import task_ref_lookup_scope

    scope = task_ref_lookup_scope(home)
    supplied_home = home.absolute()
    found: set[str] = set()
    missing: set[str] = set()
    decided: set[str] = set()
    for task_id, raw in paths:
        if task_id in found:
            continue
        address = Path(raw)
        if address.is_relative_to(supplied_home):
            address = address.relative_to(supplied_home)
        parts = _discovery_state_path(scope.owner_root, str(address))
        if parts is None or len(parts) != 5 or parts[0] not in {"runs", "tasks"}:
            decided.add(task_id)
            continue
        candidate, state, reason = _read_candidate(scope, Path(*parts[:-2]), task_id)
        if reason == "missing_state":
            missing.add(task_id)
        else:
            decided.add(task_id)
            if candidate is not None and str(state.get("status") or "").strip().upper() in _UNFINISHED_RUN_STATUSES:
                found.add(task_id)

    # 已核实终态或被拒绝的定位都不扩大查找，即使同一任务的另一份指针缺失。
    missing.difference_update(decided)
    if missing:
        # 复用已有同户日期枚举和单叶 no-follow / 归属验证；历史快照不是权限证明。
        for parts in _task_discovery_paths(scope.owner_root, links=False):
            if parts is None:
                continue
            candidate, state, _reason = _read_candidate(scope, Path(*parts[:-2]))
            if candidate is None:
                continue
            task_id = state["task_id"]
            if task_id in missing and str(state.get("status") or "").strip().upper() in _UNFINISHED_RUN_STATUSES:
                found.add(task_id)
                missing.remove(task_id)
                if not missing:
                    break
    return found


# LLM: 仅缓存物理指纹未变文件的字符串投影；扫描器可传已读stat，失败不缓存。
# 函数用途: 读取任务链接或运行状态文件的 task_id 与 status，未变化文件复用内存指纹快照。
def _read_cached_task_status_fields(path: Path, *, stat_result=None) -> tuple[str, str] | None:
    return _read_task_status_fields_verified(path, stat_result=stat_result)[0]


# LLM: 第二个返回值表示字段与入参 stat 的指纹一致（同指纹缓存命中，或读前读后指纹未变）；读期间文件变了就是
#   False，扫描器据此不把它当稳定终态。T6-20：扫描器不再为确认这一点再查一次缓存（每次读两次 get 会让冷读也
#   计成 50% 命中，并且 LRU 多挪一次）。
# 函数用途: 读取任务状态字段，并说明这份字段是否对应入参 stat 的物理指纹。
def _read_task_status_fields_verified(
    path: Path, *, stat_result=None, cache_active=True, link_hint=False,
) -> tuple[tuple[Any, ...] | None, bool]:
    try:
        before_st = path.lstat() if stat_result is None else stat_result
    except OSError:
        return None, False
    before_fp = (before_st.st_ino, before_st.st_size, before_st.st_mtime_ns, before_st.st_ctime_ns)
    key = str(path)
    cached = _TASK_STATUS_CACHE.get(key)
    if cached is not None and cached[0] == before_fp and not link_hint:
        return (cached[1], cached[2]), True
    try:
        with os.fdopen(nofollow_fs.open_private_observed(path, os.O_RDONLY, before_st)[0], encoding="utf-8") as source:
            payload = json.load(source)
    except (OSError, UnicodeError, ValueError):
        return None, False
    if not isinstance(payload, dict):
        return None, False
    task_id = str(payload.get("task_id") or "").strip()
    status = str(payload.get("status") or "").strip()
    try:
        after_st = path.lstat()
    except OSError:
        after_st = None
    verified = False
    if after_st is not None:
        after_fp = (after_st.st_ino, after_st.st_size, after_st.st_mtime_ns, after_st.st_ctime_ns)
        if after_fp == before_fp:
            if status.upper() in _SETTLED_LEDGER_STATUSES or conversation_task_link_is_terminal(status):
                if cached is not None:
                    _TASK_STATUS_CACHE.pop(key, None)
            elif cache_active:
                entry_bytes = len(key) + len(task_id) + len(status) + _TASK_STATUS_CACHE_ENTRY_OVERHEAD_BYTES
                _TASK_STATUS_CACHE.put(key, (after_fp, task_id, status), size_bytes=entry_bytes)
            verified = True
    if link_hint and status.lower() == THREAD_TASK_LINK_ACTIVE_STATUS:
        raw = payload.get("task_path")
        # 缺字段/空串是旧格式；错误类型不能当作旧式关联去找另一个账本。
        if raw is None or raw == "":
            hint = (None, _legacy_link_day(payload.get("created_at")))
        else:
            hint = (raw, None) if isinstance(raw, str) else None
        return (task_id, status, hint), verified
    return (task_id, status), verified


# LLM: 链接生命周期、账本交集与 runtime 权威不变；只保留待观察记录，每轮复核其文件指纹。
# 函数用途: 从默认/配置关联及运行账本中找仍须驱动的任务，并保留崩溃补关路径。
def unfinished_task_ids(
    owner_home: Path,
    *,
    deadline_out: list[float] | None = None,
    conversation_tasks_dir: Path | None = None,
) -> list[str]:
    """owner 名下未完成任务 id 列表——link active(生命周期权威)且账本非终态(交叉验证)。

    link(workspace 下 ``conversations/tasks/<task_id>.json``)由 bind_task 同步写,
    status=active 是生命周期在册;但 link 单独不够:线程 goal/协作/audit 任务 bind 后
    link 也是 active,它们各有自己的驱动通道(thread_goal_continue/协作事件/audit 通道),
    不该落 task_ledger_resume(测试实锤 9 例回归)。账本(tasks/<date>/<name>/work/
    state.json)由任务运行时写,只有真正开始跑的任务才有——两者取交集就是「在册且
    在跑,需要兜底驱动」的任务。

    反向排除:子代理 DONE 后账本残留 RUNNING(真机:7 月旧任务 932h 无终态)但 link
    已终态;影子账本(task-path: 指纹寻址,无 link)。发现层用它判硬事实,后台 tick
    用它把任务落成续跑 wake——两处同一把尺。坏文件跳过。

    LLM: ``deadline_out`` 只用于收集"执行权锁过期"这一时间边界(锁过期后同一任务会重新进入
    候选,none → hard);不传参时行为与旧实现逐字一致。``conversation_tasks_dir`` 是调用方 agent 实际
    在用的会话存储关联目录(``conversation_store.storage.tasks_dir``,由 runtime_paths 同一解析入口算出);
    配置了 conversation_workspace 指向默认布局之外时,它补进扫描与补关,不传或就在默认布局里时行为不变。"""
    links_root = owner_home / "workspace" / "runtime" / "workspaces"
    links_by_task: dict[str, Path] = {}
    located: dict[tuple[str, str], None] = {}
    legacy: dict[str, str | None] = {}
    link_scans, link_dirs = _conversation_task_link_scan(links_root, conversation_tasks_dir)
    active_rows = sorted(
        ((task_id, path, scan.records[path.name]) for scan in link_scans for task_id, _, path in scan.active_rows),
        key=lambda row: str(row[1]), reverse=True,
    )
    for task_id, path, (fingerprint, fields) in active_rows:
        # 保留原来选中的关联供 runtime 权威补关；同户可有多份有效关联，逐个定位直到有正证明。
        links_by_task.setdefault(task_id, path)
        hint = fields[2]
        if hint is None:
            continue
        address, day = hint
        if address is None:
            legacy.setdefault(task_id, day)
        elif fingerprint is not None and path.stem == task_id:
            located[task_id, address] = None
    repo = _runtime_repo_for_owner(owner_home)
    if repo is not None:
        _reconcile_terminal_conversation_task_runs(repo, {}, link_dirs, link_scans=link_scans)
    if not legacy and owner_home in _LEDGER_DATES_BY_OWNER:
        _forget_idle_ledger(owner_home)
    if not links_by_task:
        return []
    if legacy:
        located.update(dict.fromkeys(_remembered_legacy_paths(owner_home, legacy).items()))
    try:
        ledger_ids = _located_wake_ids(owner_home, located) if located else set()
        unresolved = {task_id: day for task_id, day in legacy.items() if task_id not in ledger_ids}
        ledger_ids.update(_legacy_wake_ids(owner_home, unresolved))
    except OSError:
        return []
    candidates = [task_id for task_id in links_by_task if task_id in ledger_ids]
    return _filter_by_runtime_authority(
        owner_home,
        candidates,
        links_by_task,
        deadline_out=deadline_out,
    )


@dataclass
class _WakeSlice:
    deadline: float
    resources: ExitStack = field(default_factory=ExitStack)
    locator: tuple | None = None
    unavailable: OSError | ValueError | sqlite3.Error | None = None
    folders: dict[Path, set[str] | None] = field(default_factory=dict)
    streams: dict[tuple[str, Path], bool] = field(default_factory=dict)

    @contextmanager
    def locator_probe(self, home):
        check_io_deadline(self.deadline)
        if self.unavailable is not None:
            raise self.unavailable.with_traceback(None)
        try:
            if self.locator is None:
                self.locator = self.resources.enter_context(_RetirementRead(self.deadline).locator_probe(home))
            yield self.locator
        except (OSError, ValueError, sqlite3.Error) as exc:
            # 打不开或读锁忙只等一次；单行错误仍由当前任务处理。
            if self.locator is None or classify_sqlite_operational_error(exc) == "bounded_backoff":
                self.unavailable = exc
            raise

    def missing(self, path):
        names = self.folders.get(path.parent)
        # 忽略大小写或分解重音的文件系统上，可能同名的仍按原路径核对。
        return names is not None and unicodedata.normalize("NFD", path.name.casefold()) not in names

    def link_generation(self, home, path, wanted):
        folder = path.parent
        if wanted > 1 and folder not in self.folders:
            root = home if folder.is_relative_to(home) else folder
            limit = min(wanted, STORAGE_LANE_SLICE_ENTRIES)
            self.folders[folder] = None
            try:
                names = nofollow_fs.list_names_beneath(root, folder.relative_to(root).parts, limit=limit + 1)
                if len(names) <= limit:
                    self.folders[folder] = {unicodedata.normalize("NFD", n.casefold()) for n in names}
            # keep: WAKE_LINK_LIST_DENIED 目录只给了搜索权时仍可按原名读取。
            except PermissionError as exc:
                _LOGGER.warning("WAKE_LINK_LIST_DENIED path=%s error=%s，本片按任务名逐个核对", folder, exc)
        if self.folders.get(folder) is None:
            return _task_run_link_generation(path)
        # 名字在目录里时直接用正文读前、读后的核验取代次。
        return () if self.missing(path) else None


@dataclass
class UnfinishedTaskCursor:
    owner_home: Path
    conversation_tasks_dir: Path | None
    # 他正在被答时，读他的执行账就用这个已经开着的仓库；没有就自己只读打开。
    reader: RuntimeRepository | None = field(default=None, repr=False)
    steps: Generator[int | None | Callable, object, UnfinishedTaskScan] | None = field(default=None, repr=False)
    remaining: int = 0
    deadline: float = 0.0
    pending_read: Callable | None = field(default=None, repr=False)
    current: _WakeSlice | None = field(default=None, repr=False)

    def advance(self):
        if self.pending_read is None:
            return next(self.steps)
        # 原生成器停在本次读取，关联页和旧账本页都尚未签收。下一片用新截止时间读同一位置。
        try:
            result = self.pending_read()
        except LocalIOBudgetExpired:
            return self.pending_read
        except (OSError, ValueError, OverflowError, RecursionError, sqlite3.Error) as exc:
            self.pending_read = None
            return self.steps.throw(exc)
        self.pending_read = None
        return self.steps.send(result)


@dataclass(frozen=True)
class UnfinishedTaskScan:
    task_ids: tuple[str, ...] = ()
    complete: bool = False
    cursor: UnfinishedTaskCursor | None = None
    stop_reason: str = "budget"
    deferred_task_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _WakeSweep:
    started_at: float
    revisit: dict[Path, frozenset[str]]


# 只记本进程走到末页的时刻和仍需点查的旧任务。调度器逐出不丢号，进程重启重新接管。
_WAKE_SWEEPS: OrderedDict[tuple[int, Path], _WakeSweep] = OrderedDict()


@dataclass
class WakeReconcileQueue:
    """同一轮只保存未结编号和字条原行。续片不持有连接，提交时还要核对原行。"""

    owner_home: Path
    started_at: float
    pending: dict[str, dict] = field(default_factory=dict)
    after: tuple[float, int] | None = None
    finished: _WakeSweep | None = None

    # 函数用途: 冻结一页字条，同一字条在读取期间改期只保留最新读到的版本。
    def read_page(self, reader, limit):
        if reader.db_path.absolute().parent != self.owner_home:
            raise ValueError(
                f"WAKE_RECONCILE_OWNER_MISMATCH 库 {reader.db_path} 不在 {self.owner_home}，"
                "未读取字条，请核对调度器绑定的用户目录"
            )
        rows, self.after = reader.pending_wakes_reconcile_page(self.after, limit)
        for row in rows:
            if _wake_task_name_valid(row["root_task_id"]):
                self.pending[row["wake_id"]] = row
            else:
                _LOGGER.warning("WAKE_TASK_ID_INVALID wake=%s，保留原字条", row["wake_id"])
        return len(rows)

    # 函数用途: 调度器接到末页后才记账，被撤销的读取不能跳过下次自愈。
    def finish(self):
        if self.finished is None:
            return False
        key = os.getpid(), self.owner_home
        with _OWNER_FACT_LOCK:
            _WAKE_SWEEPS[key] = self.finished
            _WAKE_SWEEPS.move_to_end(key)
            if len(_WAKE_SWEEPS) > _SETTLED_OWNER_MAX_COUNT:
                _WAKE_SWEEPS.popitem(last=False)
        return self.finished.started_at == self.started_at


class _UnfinishedTaskSourceChanged(OSError):
    # 函数用途: 已读的旧代正文不能用于唤醒，仍按实耗扣减分片。
    def __init__(self, path, bytes_read):
        super().__init__(f"唤醒记录读取时换代 {path}")
        self.bytes_read = bytes_read


def unfinished_task_ids_slice(
    owner_home: Path,
    *,
    cursor: UnfinishedTaskCursor | None = None,
    entry_limit: int,
    time_budget: float,
    conversation_tasks_dir: Path | None = None,
    reader: RuntimeRepository | None = None,
    queue: WakeReconcileQueue | None = None,
) -> UnfinishedTaskScan:
    """按预算续扫。覆盖不完整时，只发布已核实的正向候选。"""
    owner_home = Path(owner_home)
    if cursor is None:
        cursor = UnfinishedTaskCursor(owner_home, conversation_tasks_dir, reader)
        cursor.steps = _unfinished_task_scan_steps(cursor, queue)
    if cursor.steps is None or (cursor.owner_home, cursor.conversation_tasks_dir) != (owner_home, conversation_tasks_dir):
        return UnfinishedTaskScan(stop_reason="source_changed")
    deadline = time.monotonic() + time_budget
    cursor.deadline = deadline
    cursor.remaining = max(1, entry_limit)
    remaining_bytes = STORAGE_LANE_SLICE_BYTES
    current = cursor.current = _WakeSlice(deadline)
    try:
        while cursor.remaining > 0 and remaining_bytes > 0:
            if time.monotonic() >= deadline:
                break
            cursor.remaining -= 1
            size = cursor.advance()
            if callable(size):
                cursor.pending_read = size
                break
            if size is not None:
                remaining_bytes -= size
    except StopIteration as done:
        cursor.steps = None
        return done.value
    except (OSError, ValueError, sqlite3.Error):
        cursor.steps = None
        return UnfinishedTaskScan(stop_reason="source_unreadable")
    finally:
        cursor.current = None
        current.unavailable = None
        try:
            current.resources.close()
        # keep: WAKE_LOCATOR_CHANGED 片末探针发现换库，已核实的原件仍有效，下一片重开。
        except sqlite3.DatabaseError as exc:
            _LOGGER.warning("WAKE_LOCATOR_CHANGED path=%s error=%s，下一片重新定位", owner_home, exc)
    return UnfinishedTaskScan(cursor=cursor)


@dataclass
class _UnfinishedTaskCoverage:
    stop_reason: str = "complete"
    page_busy: bool = False

    def changed(self) -> None:
        self.stop_reason = "source_changed"

    def unreadable(self) -> None:
        if self.stop_reason == "complete":
            self.stop_reason = "source_unreadable"

    # 函数用途: 只中止出错的目录页，库忙交给已有调度退避，已核实的候选照常交付。
    def page_error(self, directory, exc):
        self.unreadable()
        self.page_busy |= classify_sqlite_operational_error(exc) == "bounded_backoff"
        if _OwnerHomeDiagnosticLedger.claim(f"wake-cursor:{directory}:{type(exc).__name__}"):
            _LOGGER.warning("WAKE_SCAN_PAGE_DEFERRED path=%s error=%s，保留原续点，下轮复核", directory, exc)


# 函数用途: 只用单层任务名寻址，库里损坏的编号不能把读取带到关联目录外。
def _wake_task_name_valid(task_id):
    return (isinstance(task_id, str) and bool(task_id) and task_id == task_id.strip()
            and task_id not in {".", ".."} and not any(c in task_id for c in ("/", chr(92), chr(0)))
            and Path(task_id).name == task_id)


# 函数用途: 先取仍未终止的主执行和本轮补关页，只有自愈日再枚举关联文件。
def _unfinished_task_scan_steps(cursor, queue):
    home = cursor.owner_home
    previous_sweep = None
    if queue is not None:
        key = os.getpid(), home.absolute()
        with _OWNER_FACT_LOCK:
            previous_sweep = _WAKE_SWEEPS.get(key)
    sweep = previous_sweep is None or not 0 <= queue.started_at - previous_sweep.started_at < DAY_SECONDS
    history = None
    sweep_times = []
    links_root = home.joinpath(*_TASK_DISCOVERY_WORKSPACE)
    link_dirs: list[Path] = []
    namespace: dict[Path, tuple[int, ...]] = {}
    coverage = _UnfinishedTaskCoverage()
    # 独立扫描要报告整批覆盖率。调度器按任务隔离坏记录，不让无关字条永远无法清理。
    leaf_coverage = coverage if queue is None else _UnfinishedTaskCoverage()
    namespace_coverage = _UnfinishedTaskCoverage()
    matches = {}
    unlocated = {}
    candidates = {}
    previous_names = previous_sweep.revisit if previous_sweep is not None else {}
    local_names: dict[Path, set[str]] = {}
    completed_pages = {}
    settled_legacy = set()

    # 函数用途: 字条和主执行还不知道目录。旧关联只回原目录查，不混入全户候选。
    def direct_names(directory):
        known = previous_names.get(directory, ())
        if known:
            local_names[directory] = set(known)
        return candidates.keys() | known

    main_tasks = set()
    deferred = set()
    open_runs = ()
    runtime_db_busy = False
    repo = reader = None
    db_path = runtime_db_path(home)
    if cursor.reader is not None and cursor.reader.db_path.absolute() != db_path.absolute():
        raise ValueError("唤醒对账的运行库不属于当前用户目录")
    if queue is not None:
        while queue.after is not None:
            yield
            limit = max(1, min(cursor.remaining + 1, STORAGE_LANE_SLICE_ENTRIES))
            cursor.remaining -= max(0, queue.read_page(cursor.reader, limit) - 1)
        for row in queue.pending.values():
            candidates[row["root_task_id"]] = row["created_at"]
            yield
    if db_path.exists():
        kept_files.release_readonly_probe(home, scope="user")
        repo = RuntimeRepository(db_path, existing_only=True, existing_write_busy_timeout_ms=0)
        reader = cursor.reader or RuntimeRepository(db_path, existing_only=True, read_only=True)
        try:
            after = None
            while True:
                limit = max(1, min(cursor.remaining + 1, STORAGE_LANE_SLICE_ENTRIES))
                rows, after = reader.open_main_wake_page(after, limit)
                for row in rows:
                    if not _wake_task_name_valid(row["task_id"]):
                        _LOGGER.warning("WAKE_TASK_ID_INVALID run=%s，跳过无效任务编号", row["task_run_id"])
                        continue
                    candidates[row["task_id"]] = row["created_at"]
                    main_tasks.add(row["task_id"])
                cursor.remaining -= len(rows)
                yield
                if after is None:
                    break
            open_runs = repo.next_open_task_runs_reconcile_page(reader)
            if queue is not None and sweep:
                history = partial(
                    _unfinished_task_resume, reader, repo, queue.started_at, sweep_times,
                    direct_names, local_names, completed_pages,
                )
            yield
        except (OSError, ValueError, sqlite3.Error) as exc:
            if classify_sqlite_operational_error(exc) == "bounded_backoff":
                runtime_db_busy = True
            else:
                coverage.unreadable()
                _LOGGER.warning("WAKE_RECONCILE_DB_UNREADABLE path=%s error=%s", db_path, exc)
    closeout_ids = {row["task_id"] for row in open_runs}
    if sweep or candidates or previous_names or open_runs:
        try:
            extra = _configured_task_links_dir(links_root, cursor.conversation_tasks_dir)
        except (OSError, RuntimeError):
            namespace_coverage.unreadable()
            extra = None
        unseen = set()
        if not sweep:
            for names in previous_names.values():
                unseen.update(names)
            unseen.difference_update(candidates)

        # 函数用途: 旧版可能移走关联。原位置全失的编号本轮就去其它目录点查，仍不枚举历史。
        def paths():
            yield from _unfinished_task_link_source_paths(
                cursor, links_root, extra, coverage, link_dirs, namespace, namespace_coverage,
                None if sweep else direct_names, history,
            )
            if unseen:
                missing = tuple(unseen)
                for folder in link_dirs:
                    checked = previous_names.get(folder, ())
                    for task_id in missing:
                        if task_id not in checked:
                            yield folder / f"{task_id}.json"

        for path in paths():
            if path is None:
                yield
                continue
            task_id = path.stem
            local = local_names.get(path.parent)
            pending = local is not None and task_id in local
            if pending:
                local.remove(task_id)
            try:
                link_generation, link = yield from _unfinished_task_read(home, path, "link", task_id)
                if link is None:
                    continue
                unseen.discard(task_id)
                if link["status"].strip().lower() != THREAD_TASK_LINK_ACTIVE_STATUS:
                    continue
                pending = True
                stamps = _unfinished_task_dates(cursor, task_id, link, link_generation, candidates.get(task_id))
                for state in _unfinished_task_states(cursor, task_id, link, stamps):
                    if callable(state):
                        state = yield from _read_in_wake_slice(state)
                        if state is None:
                            continue
                    generation, ledger = yield from _unfinished_task_read(home, state, "ledger", task_id)
                    if ledger is None:
                        continue
                    pending = ledger["status"].strip().upper() in _UNFINISHED_RUN_STATUSES
                    if pending:
                        previous = matches.get(task_id)
                        if previous is None or str(path) > str(previous[0]):
                            matches[task_id] = path, link_generation, state, generation
                    break
                else:
                    # 仅在所有确定位置都缺失时再找旧账本。不能用同号旧件推翻已知终态。
                    if task_id not in unlocated or str(path) > str(unlocated[task_id][0]):
                        unlocated[task_id] = path, link_generation
            except _UnfinishedTaskSourceChanged:
                pending = True
                leaf_coverage.changed()
                deferred.add(task_id)
            except (OSError, ValueError, OverflowError, RecursionError, sqlite3.Error) as exc:
                # 首次看到的活动关联可能还没有主执行。账本读错也要随本页留下复核位置。
                if pending or task_id in candidates or task_id in closeout_ids or task_id in matches:
                    deferred.add(task_id)
                leaf_coverage.unreadable()
                if _OwnerHomeDiagnosticLedger.claim(f"wake-task:{path}:{type(exc).__name__}"):
                    _LOGGER.warning("WAKE_TASK_UNREADABLE path=%s error=%s，保留该任务，继续核对其它任务", path, exc)
            if pending and queue is not None and task_id not in main_tasks:
                local_names.setdefault(path.parent, set()).add(task_id)

    if unlocated:
        try:
            yield from _unfinished_task_legacy(
                cursor, reader if queue is not None else None, repo, sweep, unlocated, matches, deferred, coverage,
                settled_legacy,
            )
        except sqlite3.Error as exc:
            coverage.page_error(home / "tasks", exc)

    # 补关核对关联目录拓扑及指定任务的所有关联。无关链接和账本的写入不影响该证据。
    yield from _unfinished_task_verify_namespace(namespace, namespace_coverage)
    if open_runs and namespace_coverage.stop_reason == "complete" and not coverage.page_busy:
        page = _TaskRunCloseoutPage(link_dirs)
        for task_run in open_runs:
            if not _wake_task_name_valid(task_run["task_id"]) or task_run["task_id"] in deferred:
                continue
            outcome = yield from _reconcile_terminal_conversation_task_run(
                repo, task_run, page, namespace=namespace, cursor=cursor, wanted=len(closeout_ids),
            )
            runtime_db_busy |= outcome == "task_run_writer_busy"
            if outcome == "task_run_link_unreadable":
                leaf_coverage.unreadable()
                deferred.add(task_run["task_id"])
            yield
    yield from _unfinished_task_verify_namespace(namespace, namespace_coverage)

    filtered = []
    busy_tasks = []
    for task_id, (link, link_generation, state, generation) in matches.items():
        yield
        if task_id in deferred:
            continue
        if (_unfinished_task_observe_leaf(link, "link", leaf_coverage) != link_generation
                or _unfinished_task_observe_leaf(state, "ledger", leaf_coverage) != generation):
            leaf_coverage.changed()
            deferred.add(task_id)
            continue
        filtered.extend(_filter_by_runtime_authority(
            home, [task_id], {task_id: link},
            positive_only=coverage.page_busy or namespace_coverage.stop_reason != "complete",
            busy_tasks=busy_tasks, ledger_root=state.parent.parent, reader=cursor.reader,
        ))
    reason = namespace_coverage.stop_reason
    if reason == "complete":
        reason = coverage.stop_reason
    complete = reason == "complete"
    if busy_tasks:
        reason = "task_lock_busy"
    elif runtime_db_busy or coverage.page_busy:
        reason = "runtime_db_busy"
    # 缺页时不交付完成日期。已读页的续点、待复核编号仍在本户库中，下一轮从缺页接上。
    if queue is not None and complete and not runtime_db_busy:
        # 只留缺少主执行行的未结任务和暂时无法核实的旧候选，下一轮仍须重读文件。
        # 旧版的关联与账本分开发布。暂缺的账本即使没有排队字条，也要在下一次常规对账点查。
        revisit = (set(filtered) | deferred | (unlocated.keys() - matches.keys() - settled_legacy)) - main_tasks
        revisit.update(busy_tasks)
        # 关联页先于旧账本落盘。整轮核完才收回终态编号，中断只会多查，不会漏查。
        if settled_legacy:
            for directory, publish in completed_pages.items():
                active = local_names[directory]
                closed = (active & settled_legacy) - revisit
                if closed:
                    active.difference_update(closed)
                    try:
                        publish({})
                    except (OSError, sqlite3.Error) as exc:
                        coverage.page_error(directory, exc)
                        reason = "runtime_db_busy" if coverage.page_busy else coverage.stop_reason
                        return UnfinishedTaskScan(task_ids=tuple(filtered), stop_reason=reason,
                                                  deferred_task_ids=tuple(sorted(deferred.union(busy_tasks))))
                    yield
        queue.finished = _WakeSweep(
            min(sweep_times, default=queue.started_at) if sweep else previous_sweep.started_at,
            {folder: frozenset(kept) for folder, ids in local_names.items() if (kept := ids & revisit)},
        )
    return UnfinishedTaskScan(
        task_ids=tuple(filtered), complete=complete, stop_reason=reason,
        deferred_task_ids=tuple(sorted(deferred.union(busy_tasks))),
    )


def _read_in_wake_slice(read):
    try:
        return read()
    except LocalIOBudgetExpired:
        return (yield read)


# 函数用途: 读完一个完整的 JSON 再按实耗让出本片，单个大账本也能前进。
def _unfinished_task_read(home, path, mode, task_id):
    try:
        generation, record = yield from _read_in_wake_slice(partial(_unfinished_task_record, home, path, mode, task_id))
    except _UnfinishedTaskSourceChanged as exc:
        yield exc.bytes_read
        raise
    except OSError:
        # 读不到正文也占一条，连续坏路径不能越过分片上限。
        yield
        raise
    except (ValueError, RecursionError):
        # 内容损坏，无法用已核实的长度记账，本片不再读下一份。
        yield STORAGE_LANE_SLICE_BYTES
        raise
    yield generation[2] if generation else None
    return generation, record


# 函数用途: 只读本户一个确定位置，先核文件类型，再核读前读后代次、任务号和显式归属。
def _unfinished_task_record(home, path, mode, task_id):
    if not (mode == "ledger" and task_id is None) and not _wake_task_name_valid(task_id):
        raise ValueError("无效的唤醒任务编号")
    try:
        generation = _unfinished_task_state_fp(path, mode)
    except _UnfinishedTaskSourceChanged:
        return (), None
    if not generation:
        return (), None
    root = home if path.is_relative_to(home) else path.parent
    data = read_bytes_beneath(root, path.relative_to(root).parts, max_bytes=None)
    if data is None:
        raise _UnfinishedTaskSourceChanged(path, 0)
    try:
        observed = _unfinished_task_state_fp(path, mode)
    except _UnfinishedTaskSourceChanged as exc:
        raise _UnfinishedTaskSourceChanged(path, len(data)) from exc
    if observed != generation:
        raise _UnfinishedTaskSourceChanged(path, len(data))
    record = json.loads(data)
    if task_id is None and isinstance(record, dict):
        task_id = record.get("task_id")
    if (not isinstance(record, dict) or not _wake_task_name_valid(task_id)
            or not _discovery_state_matches(home, record, task_id)
            or not isinstance(record.get("status"), str) or not record["status"].strip()):
        raise ValueError(f"任务编号、归属或状态不符 {path}")
    return generation, record


# 函数用途: 旧版只把任务号写在账本里面，目录名不作身份依据，坏账本只隔离这一份。
def _unfinished_task_old_state(home, parts, wanted, matches, locations, coverage, settled):
    path = home.joinpath("tasks", *parts, "work", "state.json")
    try:
        generation, state = yield from _unfinished_task_read(home, path, "ledger", None)
    except _UnfinishedTaskSourceChanged:
        coverage.changed()
        return
    except (OSError, ValueError, RecursionError) as exc:
        if _OwnerHomeDiagnosticLedger.claim(f"wake-task:{path}:{type(exc).__name__}"):
            _LOGGER.warning("WAKE_TASK_UNREADABLE path=%s error=%s，保留旧账本并继续核对", path, exc)
        return
    if state is None or state["task_id"] not in wanted:
        return
    task_id = state["task_id"]
    status = state["status"].strip().upper()
    if status in _UNFINISHED_RUN_STATUSES:
        matches[task_id] = *wanted.pop(task_id), path, generation
        locations[task_id] = parts
    elif status in _SETTLED_LEDGER_STATUSES:
        # 不能提前从 wanted 删除，后面还可能有同号的活动账本。
        settled.add(task_id)


# 函数用途: 旧目录只在日扫逐页查一次，五分钟轮次只重读找到过的原件。续点不授予唤醒权。
def _unfinished_task_legacy(cursor, reader, repo, sweep, unlocated, matches, deferred, coverage, settled):
    home = cursor.owner_home
    root = home / "tasks"
    wanted = {key: value for key, value in unlocated.items() if key not in matches and key not in deferred}
    if not wanted:
        return
    position, known, locations = {}, {}, {}
    persist = None
    if reader is not None:
        raw, persist = _unfinished_task_checkpoint(reader, repo, "wake.reconcile.legacy", root)
        if raw is not None:
            try:
                body, checksum = json.loads(raw)
                if hashlib.sha256(body.encode()).hexdigest() != checksum:
                    raise ValueError("旧账本续点校验不符")
                saved = json.loads(body)
                page = saved["position"]
                if (not isinstance(page, dict) or page and (
                        not isinstance(page["days"], dict) or not isinstance(page["folders"], dict)
                        or page["day"] and not _wake_task_name_valid(page["day"]))):
                    raise ValueError("旧账本目录续点无效")
                for task_id, parts in saved["locations"].items():
                    if not isinstance(parts, list) or len(parts) != 2 or not all(map(_wake_task_name_valid, parts)):
                        raise ValueError("旧账本位置无效")
                    known[task_id] = parts
                position = page
            # keep: 损坏的是派生续点，丢弃整份提示后照常分页核对原账本。
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
                known.clear()
                _LOGGER.warning("WAKE_SCAN_CURSOR_INVALID path=%s error=%s，重新核对旧目录", root, exc)
    for task_id in wanted.keys() & known.keys():
        yield from _unfinished_task_old_state(home, known[task_id], wanted, matches, locations, coverage, settled)
    if not sweep:
        return
    try:
        generation = _unfinished_task_dir_fp(root)
        if not generation:
            return
        days, day, folders = {}, "", {}
        if position and position["days"].get("directory_identity") == list(generation[:2]):
            days, day, folders = position["days"], position["day"], position["folders"]
        while wanted:
            if not day:
                names, days, complete = directory_page(home, ("tasks",), days, 1, require_dir_fd=False)
                yield
                if not names:
                    if complete:
                        break
                    if not days.get("last_scanned"):
                        coverage.unreadable()
                        return
                    continue
                day = names[0]
                entry = (root / day).lstat()
                if not S_ISDIR(entry.st_mode) or os.name == "nt" and entry.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                    day = ""
                    continue
            parts = ("tasks", day)
            before = _unfinished_task_dir_fp(home.joinpath(*parts))
            limit = max(1, min(cursor.remaining, STORAGE_LANE_SLICE_ENTRIES))
            names, following, complete = directory_page(home, parts, folders, limit, require_dir_fd=False)
            cursor.remaining -= following.get("last_scanned", len(names))
            yield
            for name in names:
                yield from _unfinished_task_old_state(home, (day, name), wanted, matches, locations, coverage, settled)
                if not wanted:
                    break
            if before != _unfinished_task_dir_fp(home.joinpath(*parts)):
                coverage.changed()
            if not complete and not following.get("last_scanned"):
                coverage.unreadable()
                return
            day, folders = ("", {}) if complete else (day, following)
            if persist is not None and wanted:
                page = {"days": days, "day": day, "folders": folders}
                persist(json.dumps({"position": page, "locations": locations}))
        if _unfinished_task_dir_fp(root) != generation:
            coverage.changed()
        if persist is not None:
            persist(json.dumps({"position": {}, "locations": locations}))
    except (OSError, ValueError, RuntimeError) as exc:
        coverage.unreadable()
        _LOGGER.warning("WAKE_LEGACY_DIRECTORY_UNREADABLE path=%s error=%s，保留上次续点", root, exc)


# 函数用途: 已取消的主执行不在未结页里。旧关联缺时间时还可按任务登记时间和关联文件修改时间寻址。
def _unfinished_task_dates(cursor, task_id, link, link_generation, created_at):
    yield link.get("created_at")
    yield created_at
    if cursor.reader is not None:
        task = cursor.reader.get_task(task_id)
        if task is not None:
            yield task["created_at"]
    # 文件时间只用来找目录，内容仍须通过任务号、归属和状态核验。
    yield link_generation[3] / 1_000_000_000


# 函数用途: 优先按关联定位。旧关联按本地日期和任务键点查，跨午夜时也只查相邻两日。
def _unfinished_task_states(cursor, task_id, link, stamps):
    home = cursor.owner_home
    raw = link.get("task_path")
    checked = set()
    if raw is not None and raw != "":
        parts = _discovery_state_path(home, raw)
        # 子代理等关联指向的不是运行目录，那里没有运行账本。绝不读它，按编号和日期照常找。
        if parts is not None and len(parts) == 5 and parts[0] in ("runs", "tasks"):
            path = home.joinpath(*parts)
            checked.add(path)
            yield path
    storage_key = owner_run_storage_key(task_id)
    for stamp in stamps:
        if type(stamp) not in (int, float) or not 0 < stamp < math.inf:
            continue
        day = datetime.fromtimestamp(stamp).date()
        for shift in (0, -1, 1):
            path = home / "runs" / (day + timedelta(days=shift)).isoformat() / storage_key / "work/state.json"
            if path not in checked:
                checked.add(path)
                yield path
    # 旧版具名目录只读已有定位投影，不触发目录回填。
    def indexed():
        parts = _discovery_indexed_state_path(home, task_id, cursor.current)
        if parts is not None and len(parts) == 5 and parts[0] in ("runs", "tasks"):
            path = home.joinpath(*parts)
            if path not in checked:
                return path
        return None

    yield indexed


def _unfinished_task_verify_namespace(namespace, coverage):
    for path, expected in namespace.items():
        try:
            if not _task_run_link_directory_matches(path, expected):
                coverage.changed()
        except OSError:
            coverage.unreadable()
        yield


# 函数用途: 默认工作区和配置的关联目录共用同一组补关凭据。
def _unfinished_task_link_source_paths(
    cursor, links_root, extra, coverage, link_dirs, namespace, namespace_coverage, candidates, history,
):
    for workspace in _unfinished_task_names(
        cursor, links_root, coverage, namespace=namespace, namespace_coverage=namespace_coverage,
    ):
        if workspace is not None:
            folder = links_root / workspace / "conversations" / "tasks"
            yield from _unfinished_task_link_paths(
                cursor, folder, coverage, link_dirs, namespace, namespace_coverage, candidates, history,
            )
        yield None
    if extra is not None:
        yield from _unfinished_task_link_paths(
            cursor, extra, coverage, link_dirs, namespace, namespace_coverage, candidates, history, required=True,
        )


def _unfinished_task_link_paths(
    cursor, folder, coverage, link_dirs, namespace, namespace_coverage, candidates, history, *, required=False,
):
    for name in _unfinished_task_names(
        cursor, folder, coverage, link_dirs=link_dirs, namespace=namespace,
        namespace_coverage=namespace_coverage, required=required, candidates=candidates, history=history,
    ):
        yield folder / name if name is not None and name.endswith(".json") else None


def _unfinished_task_observe_leaf(path, mode, coverage):
    try:
        return _unfinished_task_state_fp(path, mode)
    except _UnfinishedTaskSourceChanged:
        coverage.changed()
        return None
    except OSError:
        coverage.unreadable()
        return None


def _unfinished_task_state_fp(path, mode):
    try:
        st = path.lstat()
    except FileNotFoundError:
        if mode != "ledger":
            raise _UnfinishedTaskSourceChanged(path, 0) from None
        return ()
    if not S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OSError(f"任务记录不是独立普通文件 {path}")
    return _directory_metadata(st) if mode == "closeout" else cache_stat_signature(st)


def _unfinished_task_dir_fp(directory):
    try:
        info = directory.lstat()
        if not S_ISDIR(info.st_mode) or os.name == "nt" and info.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(f"对账目录不是独立目录 {directory}")
        return _directory_metadata(info)
    except (FileNotFoundError, NotADirectoryError):
        return ()


# 函数用途: 关联目录和旧账本共用本户的比较写入，别的进程先提交就不再覆盖。
def _unfinished_task_checkpoint(reader, repo, key, directory):
    with reader._runtime_connection() as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    expected = row[0] if row else None
    current_writer = True

    # 函数用途: 只在该页的候选全部核对后，将续点和仍须重读的位置一起提交。
    def persist(body):
        nonlocal expected, current_writer
        if not current_writer:
            return
        value = json.dumps([body, hashlib.sha256(body.encode()).hexdigest()])
        if value == expected:
            return
        try:
            with repo.transaction() as conn:
                if expected is None:
                    changed = conn.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)", (key, value))
                else:
                    changed = conn.execute("UPDATE metadata SET value=? WHERE key=? AND value=?", (value, key, expected))
                current_writer = changed.rowcount == 1
            expected = value
        # 写失败必须停在上一页，不能让下一次成功写入越过本页。
        except OSError as exc:
            if _OwnerHomeDiagnosticLedger.claim(f"wake-cursor:{directory}:{type(exc).__name__}"):
                _LOGGER.warning("WAKE_SCAN_SAVE_DEFERRED path=%s key=%s error=%s，保留原续点", directory, key, exc)
            raise

    return expected, persist


# 函数用途: 在本户运行库核对关联目录的页位置。只把待重读的编号和续点一起发表，绝不持久化执行决定。
def _unfinished_task_resume(reader, repo, now, sweep_times, direct_names, local_names, completed_pages,
                            directory, generation):
    from .common.cache_freshness import cache_entry_trustworthy

    key = "wake.reconcile.links." + hashlib.sha256(os.fsencode(directory.absolute())).hexdigest()
    expected, persist = _unfinished_task_checkpoint(reader, repo, key, directory)
    page, started = {}, now
    direct = direct_names(directory)
    active = local_names.setdefault(directory, set())
    initial = list(generation)
    trusted = cache_entry_trustworthy(max(generation[2:4]))
    if expected is not None:
        try:
            body, checksum = json.loads(expected)
            if hashlib.sha256(body.encode()).hexdigest() != checksum:
                raise ValueError("唤醒对账续点校验不符")
            saved = json.loads(body)
            if (not isinstance(saved["active"], list) or not all(map(_wake_task_name_valid, saved["active"]))
                    or not isinstance(saved["page"], dict) or type(saved["started"]) not in (int, float)
                    or not math.isfinite(saved["started"])):
                raise ValueError("唤醒对账页或任务编号无效")
            if saved["page"] and saved["initial"][:2] == initial[:2]:
                # 同一目录的增删不能抹掉已读前缀。跨越变动的遍历不能出具未变证明。
                page, initial = saved["page"], saved["initial"]
                trusted = trusted and saved["trusted"] is True
                started = saved["started"]
                active.update(saved["active"])
                direct.update(active)
            elif (not saved["page"] and trusted and saved["trusted"] is True and saved["initial"] == initial
                  and 0 <= now - saved["started"] < DAY_SECONDS):
                sweep_times.append(saved["started"])
                active.update(saved["active"])
                direct.update(active)
                return None, direct, None, None
        # keep: 只重建派生续点，旧关联和待唤醒字条均原样保留。
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
            _LOGGER.warning("WAKE_SCAN_CURSOR_INVALID path=%s key=%s error=%s，重新核对本目录", directory, key, exc)
    sweep_times.append(started)

    # 函数用途: 一页只借一次库。已结束的主执行不驱动唤醒，取消投影、缺主执行和待办仍须核对原件。
    def inspect(names):
        ids = [name[:-5] for name in names if name.endswith(".json") and name[:-5] not in direct
               and _wake_task_name_valid(name[:-5])]
        if not ids:
            return []
        # 与 main_agent_run_for_task 取同一个最新根执行。目录页只是外表，不能遍历整本执行历史。
        with reader._runtime_connection() as conn:
            finished = {row[0] for row in conn.execute(
                "SELECT j.value FROM json_each(?) j WHERE ("
                "SELECT ar.status FROM agent_runs ar JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                "JOIN tasks t ON t.task_id=tr.task_id WHERE t.task_id=j.value AND ar.role='main' "
                "AND +ar.parent_agent_run_id='' ORDER BY ar.created_at DESC LIMIT 1) IN ('done','failed')",
                (json.dumps(ids),),
            )}
        return [f"{task_id}.json" for task_id in ids if task_id not in finished]

    # 函数用途: 关联页和旧账本核对共用同一比较写入，另一进程先发表就不再覆盖。
    def publish(position):
        body = json.dumps({"page": position, "initial": initial, "trusted": trusted,
                           "started": started, "active": sorted(active)})
        persist(body)

    # 函数用途: 仅在整页关联和账本读完后前进，强退至多重看本页。
    def save(following, complete):
        publish({} if complete else following)
        if complete and active:
            completed_pages[directory] = publish

    return page, direct, inspect, save


# 函数用途: 分页枚举工作区和待自愈的关联目录，正常对账只读未结编号。
def _unfinished_task_names(
    cursor, directory, coverage, *, link_dirs=None, namespace=None, namespace_coverage=None, required=False,
    candidates=None, history=None,
):
    try:
        generation = _unfinished_task_dir_fp(directory)
    except OSError:
        coverage.unreadable()
        if namespace_coverage is not None:
            namespace_coverage.unreadable()
        return
    if namespace is not None:
        # 工作区根记录成员换代；任务目录只记录身份，具体链接在补关提交前复核。
        namespace[directory] = generation[:2] if link_dirs is not None else generation
    if not generation:
        if required:
            coverage.unreadable()
            if namespace_coverage is not None:
                namespace_coverage.unreadable()
        yield None
        return
    if link_dirs is not None:
        link_dirs.append(directory)
        if candidates is not None:
            for task_id in candidates(directory):
                yield f"{task_id}.json"
            return
    # 工作区根必须列全才能证明命名空间完整；各任务目录可按确定任务名直接复核。
    workspace_coverage = namespace_coverage if link_dirs is None else None
    try:
        # 将分页锚定在初始目录；同一目录内的并发写入不抹掉已取得的名字。
        root = cursor.owner_home if directory.is_relative_to(cursor.owner_home) else directory
        parts = directory.relative_to(root).parts
        page_cursor = {}
        if history is not None:
            page_cursor, direct, inspect, save = history(directory, generation)
            for task_id in direct:
                yield f"{task_id}.json"
            if page_cursor is None:
                return
        while True:
            limit = max(1, min(cursor.remaining, STORAGE_LANE_SLICE_ENTRIES))
            names, following, complete = directory_page(root, parts, page_cursor, limit, require_dir_fd=False)
            scanned = following.get("last_scanned", len(names))
            cursor.remaining -= scanned
            yield None
            current = _unfinished_task_dir_fp(directory)
            if current[:2] != generation[:2] or workspace_coverage is not None and current != generation:
                coverage.changed()
                if workspace_coverage is not None:
                    workspace_coverage.changed()
                if current[:2] != generation[:2]:
                    return
            if history is None:
                yield from names
            else:
                pending = inspect(names)
                yield from pending
                if complete or scanned:
                    save(following, complete)
            if complete:
                return
            if not scanned:
                coverage.unreadable()
                if workspace_coverage is not None:
                    workspace_coverage.unreadable()
                return
            page_cursor = following
    except sqlite3.Error as exc:
        coverage.page_error(directory, exc)
    except (FileNotFoundError, NotADirectoryError):
        coverage.changed()
        if workspace_coverage is not None:
            workspace_coverage.changed()
    except (OSError, ValueError, RuntimeError):
        coverage.unreadable()
        if workspace_coverage is not None:
            workspace_coverage.unreadable()


# LLM: Discovery replays the same TaskRun closeout CAS after process crashes, with the same two rules as the runtime edge
#   (conversation/task_run_closeout): one unambiguous terminal link status, or — C12c, 2026-10-01 — a link file that truly
#   does not exist (the request never promoted a conversation task, so its own agent tree governs; reason
#   no_conversation_task). "Truly absent" is a filesystem fact checked right before the CAS: any `<task_id>.json` under the
#   canonical `*/conversations/tasks` dirs or the caller runtime's configured conversation tasks dir (link_dirs from
#   _conversation_task_link_scan), readable or not, keeps the TaskRun open, and so does an incomplete directory scan
#   (link_dirs is None). The absent branch also requires the root main run to be terminal before trying the CAS. Active, conflicting,
#   unreadable or unknown link states, and unknown/active trees, stay open. Side effect: may write task_run.closed.
#   B1 (2026-12-01): before taking any guard, the read-only preview_task_run_agent_tree (the settle's own tree predicates)
#   skips candidates the CAS would refuse right now, so an active tree no longer stacks one guard per link dir plus a
#   re-read of every dir each cycle. The typed link read and the authoritative SQL tree proof both precede acquisition
#   of any link guard. The writer can only try those guards, then checks that the link generations still match.
#   Change together with test_task_run_close_without_conversation_task.py, test_owner_wake_discovery_task_run_no_link.py and
#   test_b1_task_run_reconcile_lock.py.
# 函数用途: 网关启动或周期发现时补齐“会话链接已结束（或根本没有会话任务）、代理树也已结束，但执行总账未关”的崩溃窗口。
def _reconcile_terminal_conversation_task_runs(
    repo: RuntimeRepository,
    link_statuses: dict[str, set[str]],
    link_dirs: tuple[Path, ...] | None,
    *,
    link_scans: tuple[_DirectoryProjection, ...] = (),
) -> None:
    if link_dirs is None:
        return
    try:
        open_runs = repo.next_open_task_runs_reconcile_page()
    except Exception:  # noqa: BLE001 恢复投影失败不能阻断 owner 发现
        return
    page = _TaskRunCloseoutPage(link_dirs)
    for task_run in open_runs:
        task_id = str(task_run["task_id"] or "").strip()
        try:
            statuses = set(link_statuses.get(task_id, set()))
            name = f"{task_id}.json"
            for directory, scan in zip(link_dirs, link_scans):
                statuses.update(scan.statuses.get(task_id, ()))
                # 原索引来自 scandir 的单个文件名。只补读本次待关任务可能省掉的规范终态；
                # 其他状态、非规范名和未核实条目仍由目录投影给出，原补关预判不变。
                if len(scan.records) < scan.signature[2] and name not in scan.records and Path(name).name == name:
                    fields, _verified = _read_task_status_fields_verified(directory / name, cache_active=False)
                    if fields is not None and fields[0] == task_id:
                        statuses.add(fields[1].lower())
        except Exception:  # noqa: BLE001 单条坏账不影响其它 owner 任务发现
            continue
        for _ in _reconcile_terminal_conversation_task_run(repo, task_run, page, statuses):
            pass


@dataclass
class _TaskRunCloseoutPage:
    directories: Sequence[Path]
    stores: list[Any] = field(default_factory=list)
    ordered: tuple[Path, ...] | None = None

    def prepare_stores(self):
        from .conversation.store import ConversationStore

        # 实测 6 条 × 12 工作区构造 72 次；一页复用只读入口，不缓存任务或目录代次。
        if self.ordered is None:
            self.ordered = tuple(sorted(set(self.directories)))
        for directory in self.ordered[len(self.stores):]:
            yield
            self.stores.append(ConversationStore(directory.parent, initialize=False))
        return self.stores


def _reconcile_terminal_conversation_task_run(repo, task_run, page, statuses=None, *, namespace=None, cursor=None, wanted=1):
    task_id = str(task_run["task_id"] or "").strip()
    if not task_id:
        return
    try:
        if statuses is not None:
            if not statuses and any((folder / f"{task_id}.json").exists() for folder in page.directories):
                return
            if not _task_run_reconcile_reason(repo, task_id, statuses):
                return

        # 锁外只读预检代理树：树终态 CAS 此刻必拒的候选不取任何关联目录锁，下一轮再看。
        task_run_id = str(task_run["task_run_id"] or "")
        reader = cursor.reader if cursor is not None else None
        if not (reader or repo).preview_task_run_agent_tree(task_run_id=task_run_id)["eligible"]:
            return
        stores = yield from page.prepare_stores()
        if namespace is None:
            snapshot = _task_run_link_snapshot(stores, task_id)
        else:
            snapshot = None
            for snapshot in _task_run_link_snapshot_steps(stores, task_id, cursor=cursor, wanted=wanted):
                if snapshot is not None:
                    break
                yield
        if snapshot is None:
            return
        current_statuses, generations = snapshot
        # 缺失已由精确快照证明，原事务内还会复核；不再锁外遍历一次 exists()。
        reason = _task_run_reconcile_reason(repo, task_id, current_statuses)
        if not reason:
            return
        yield
        outcome = repo.settle_task_run_if_agent_tree_terminal(
            task_run_id=task_run_id, task_id=task_id,
            operator="wake-discovery-task-run-reconcile", reason=reason,
            try_commit_guard=lambda: _task_run_link_commit_guard(stores, task_id, generations, namespace=namespace),
            require_latest_terminal_main=not current_statuses,
        )
        return outcome["reason"] if not outcome["settled"] else None
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, sqlite3.Error, DataCorruptionError) as exc:
        if classify_sqlite_operational_error(exc) == "bounded_backoff":
            return "task_run_writer_busy"
        _LOGGER.warning("TASK_RUN_LINK_UNREADABLE task=%s path=%s error=%s", task_id, repo.db_path, exc)
        return "task_run_link_unreadable"


def _task_run_link_generation(path: Path) -> tuple[int, ...]:
    """补关不能拿别处的文件作终态证明，提交前仍须核对同一份原件。"""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return ()
    if not S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise OSError(f"补关关联不是独立普通文件 {path}")
    return _directory_metadata(entry)


def _task_run_link_snapshot(stores, task_id: str):
    return next((proof for proof in _task_run_link_snapshot_steps(stores, task_id) if proof is not None), None)


# 函数用途: 逐工作区收集同一任务的关联状态和提交前需要复核的文件代次。
def _task_run_link_snapshot_steps(stores, task_id: str, *, cursor=None, wanted=1):
    """锁外完成规范关联解析。读期间换代或关联存在但无法读出时放弃本次补关。"""
    statuses: set[str] = set()
    generations = []
    for store in stores:
        path = store.storage.task_path(task_id)
        generation = ()
        if cursor is None or not cursor.current.missing(path):
            yield
            generation = (_task_run_link_generation(path) if cursor is None
                          else cursor.current.link_generation(cursor.owner_home, path, wanted))
        if generation:
            yield
        if cursor is not None and generation != ():
            observed, payload = _unfinished_task_record(cursor.owner_home, path, "closeout", task_id)
            if generation and observed != generation:
                return None
            generation = observed
        if generation:
            if cursor is None:
                link = store.tasks.load(task_id)
                if link is None or _task_run_link_generation(path) != generation:
                    return None
            else:
                from .conversation.models import ThreadTaskLink

                link = ThreadTaskLink.from_dict(payload)
        elif cursor is not None:
            from .conversation.store_tasks import _read_task_link
            from .user_space import read_packed_task_files

            packed = read_packed_task_files((path,), streams=cursor.current.streams)
            link, error = _read_task_link(path, task_id, packed=packed) if packed else (None, None)
            del packed
            if error is not None:
                raise DataCorruptionError(error["message"])
            if any(cursor.current.streams.values()):
                yield
        else:
            # 已结算并打包进本户月段的记录：原件缺失且确有打包件时才经 load 读出（读不了抛错，本次放弃）；没有打包件
            # 不多读原件。代次仍按原件缺失比较，迟到写放回散件会改变代次，提交门随即拒绝。
            from .user_space import read_packed_task_files

            link = store.tasks.load(task_id) if read_packed_task_files((path,)) else None
        if link is not None:
            statuses.add(str(link.status))
        generations.append((path, generation))
    yield statuses, generations


@contextmanager
def _task_run_link_commit_guard(stores, task_id: str, generations, *, namespace=None) -> Iterator[bool]:
    """SQLite 已持写事务，只尝试原任务锁，避免与先取任务锁的运行时互等。"""
    with ExitStack() as stack:
        try:
            for store in stores:
                stack.enter_context(store.tasks.transition_guard(task_id, blocking=False))
        except BlockingIOError:
            stack.close()
            yield False
            return
        if namespace is not None and not all(
            _task_run_link_directory_matches(path, expected) for path, expected in namespace.items()
        ):
            yield False
            return
        yield all(_task_run_link_generation(path) == generation for path, generation in generations)


def _task_run_link_directory_matches(path, expected):
    current = _unfinished_task_dir_fp(path)
    return (current[:2] if len(expected) == 2 else current) == expected


# LLM: 发现与补关共用关联状态投影；配置目录不可见时保留默认关联，只禁止按无关联补关。
# 函数用途: 返回本owner默认/额外关联目录的扫描投影和完整性标记。
def _conversation_task_link_scan(
    links_root: Path, runtime_tasks_dir: Path | None,
) -> tuple[tuple[_DirectoryProjection, ...], tuple[Path, ...] | None]:
    link_dirs = _conversation_task_link_dirs(links_root)
    extra = _configured_task_links_dir(links_root, runtime_tasks_dir)
    folders = list(link_dirs or ())
    complete = link_dirs is not None
    if extra is not None:
        if not extra.is_dir():
            complete = False
        else:
            folders.append(extra)
    scans = []
    try:
        for folder in folders:
            scans.append(_directory_scan(folder, "link"))
    except OSError:
        return tuple(scans), None
    return tuple(scans), tuple(folders) if complete else None


# LLM: 默认布局的关联目录都匹配 `<links_root>/*/conversations/tasks`，已在通配里，返回 None 免得同一目录扫两遍；
#   其余（配置的 conversation_workspace 在别处）原样返回。按 resolve(strict=False) 比较，不创建目录。
# 函数用途: 判断运行时实际会话存储的关联目录是否需要额外扫描。
def _configured_task_links_dir(links_root: Path, runtime_tasks_dir: Path | None) -> Path | None:
    if runtime_tasks_dir is None:
        return None
    folder = Path(runtime_tasks_dir)
    resolved = real_path(folder)
    in_default_layout = (
        resolved.name == "tasks"
        and resolved.parent.name == "conversations"
        and resolved.parent.parent.parent == real_path(links_root)
    )
    return None if in_default_layout else folder


# LLM: 会话任务关联的规范位置是 `<owner>/workspace/runtime/workspaces/<工作区>/conversations/tasks/<task_id>.json`
#   （store_layout.task_path）。根目录不存在说明这个 owner 从没建过会话存储，返回空元组（所有 TaskRun 都没有关联）；
#   列目录出错返回 None，调用方就不按"没有关联"补关任何一条。只做目录元数据读取。
# 函数用途: 列出本 owner 全部会话任务关联目录；列不全时明确返回 None。
def _conversation_task_link_dirs(links_root: Path) -> tuple[Path, ...] | None:
    if not links_root.is_dir():
        return ()
    try:
        workspaces = _scan_names(links_root, "ledger", "")
        # 稀疏工作区保留原glob的错误语义；大量工作区只检查固定两层目录。
        if len(workspaces) <= 32:
            return tuple(links_root.glob("*/conversations/tasks"))
        return tuple(folder for name in workspaces
                     if (folder := links_root / name / "conversations" / "tasks").is_dir())
    except OSError:
        return None


# LLM: 返回补关原因，空串表示保持打开。唯一可读的终态关联 → conversation_task_<状态>；调用者须先证明关联确实
#   不存在才能传空集。主代理执行轮也已终态时返回 no_conversation_task；其余执行仍由仓库的树终态 CAS 核对。
# 函数用途: 决定一条未关的执行总账能不能由发现层补关，以及用什么原因。
def _task_run_reconcile_reason(repo: RuntimeRepository, task_id: str, statuses: set[str]) -> str:
    if len(statuses) == 1:
        status = next(iter(statuses))
        return f"conversation_task_{status}" if conversation_task_link_is_terminal(status) else ""
    if statuses:
        return ""
    root = _main_run_row_for_task(repo, task_id)
    if root is None or str(root["status"] or "") not in AGENT_RUN_TERMINAL_STATUSES:
        return ""
    return "no_conversation_task"


def _filter_by_runtime_authority(
    owner_home: Path,
    candidates: list[str],
    links_by_task: dict[str, Path] | None = None,
    *,
    deadline_out: list[float] | None = None,
    positive_only: bool = False,
    busy_tasks: list[str] | None = None,
    ledger_root: Path | None = None,
    reader: RuntimeRepository | None = None,
) -> list[str]:
    """R1-03：runtime.db 是终态单一权威——state.json 残留 RUNNING 不再驱动。

    对每个候选 task 查 role='main' AgentRun：
      - 权威终态（done/failed/cancelled）→ 先把任务级账本（link/state.json/
        task_run）投影终态（自愈闭环，R1-03 补漏 2）；投影成功不写诊断
        （残留是「待自愈」而非冲突）；投影失败才写 status_conflict 诊断
        （可观测）。无论投影结果如何都排除——权威终态绝不参与驱动
        （自喂循环真机根因：settle 置终态后仍被每 cooldown 挂新 attempt）。
      - 权威 cancelled 但当前代次是用户 Esc / /interrupt 中断、仍在续接窗口内
        （runtime_db.user_interrupt）→ 不投影、不诊断、也不驱动，用户再发消息接着原任务；过窗口照上一条收口。
      - 非终态但有活跃执行权锁（worker 在跑）→ 排除不催（驱动链 lease 感知）。
      - 其余（含无权威记录）→ 照旧驱动。

    扫描不完整时，positive_only 仅做候选读核，跳过写入型自愈与诊断。

    LLM: 执行权锁会过期——锁一没,同一任务立刻回到候选(结论从 none 变 hard)。锁的到期时刻不在
    这里重新查库(那是额外 SQLite 查询),而是记一个短的保守重探边界 _EXEC_LOCK_REPROBE_SECONDS,
    让判定缓存最多 30s 后重新现读;不传 deadline_out 时行为与旧实现逐字一致。
    """
    if not candidates:
        return []
    repo = reader if reader is not None else _runtime_repo_for_owner(owner_home)
    if repo is None:
        return candidates  # 无权威库：保持旧行为（fail-open 不误杀）
    filtered: list[str] = []
    for task_id in candidates:
        try:
            row = _main_run_row_for_task(repo, task_id)
        except Exception:  # noqa: BLE001 完整扫描保留查询失败时的旧行为
            if not positive_only:
                filtered.append(task_id)
            continue
        if row is None:
            filtered.append(task_id)
            continue
        status = str(row["status"] or "")
        if status in AGENT_RUN_TERMINAL_STATUSES:
            if positive_only:
                continue
            if status == "cancelled" and _user_interrupt_still_resumable(repo, row, deadline_out):
                continue  # 用户中断后的续接窗口内：任务保持 active，不收成 cancelled、不写冲突诊断，也不驱动
            # 投影只对「任务终止语义」的终态执行：cancelled（孤儿回收/用户
            # 停止/会话控制）意味着任务生命周期终止，账本残留该自愈。done/
            # failed 是轮间/可重试形态——link active 是持续任务（audit/监控
            # 一轮轮跑）的正常生命周期，link 终态化会误杀它（wake stale
            # 检查把 link 终态当作「任务已死」作废 pending wake，真机教训）。
            projected = False
            if status == "cancelled":
                link_path = (links_by_task or {}).get(task_id)
                try:
                    projected = _project_task_ledger_terminal(
                        owner_home, repo, task_id, row, link_path, ledger_root=ledger_root,
                    )
                except BlockingIOError:
                    if busy_tasks is not None:
                        busy_tasks.append(task_id)
                    _add_deadline(deadline_out, time.time() + _EXEC_LOCK_REPROBE_SECONDS)
                    continue
                except Exception:  # noqa: BLE001 单条坏关联保留保护，继续处理其它候选
                    projected = False
            # 诊断只覆盖「cancelled 投影失败」：done/failed 有意不投影（轮间形态，
            # link active 是持续任务正常生命周期），不是冲突——写诊断会把
            # 正常形态每 tick 记成 ledger_stale_after_terminal 无限洪泛。
            if status == "cancelled" and not projected:
                try:
                    link_path = (links_by_task or {}).get(task_id)
                    try:
                        stat = link_path.stat() if link_path else None
                        generation = f"{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}" if stat else "missing"
                    except OSError:
                        generation = "unreadable"
                    reason_code = "locator_unresolved"
                    current = repo.main_agent_run_for_task(task_id)
                    if current is None or any(current[key] != row[key] for key in
                                             ("agent_run_id", "current_attempt_id", "current_attempt_generation")):
                        reason_code = "generation_changed"
                    elif link_path is None or not link_path.is_file():
                        reason_code = "task_link_missing"
                    else:
                        try:
                            raw = json.loads(read_private_text(link_path))
                            if not isinstance(raw, dict):
                                reason_code = "task_link_corrupt"
                            else:
                                tree = repo.preview_task_run_agent_tree(task_run_id=str(row["task_run_id"]))
                                if not tree["eligible"]:
                                    reason_code = str(tree["reason"])
                        except (ValueError, OSError, UnicodeError):
                            reason_code = "task_link_unreadable"
                    repo.append_conflict_once(
                        agent_run_id=str(row["agent_run_id"]),
                        attempt_id=str(row["current_attempt_id"] or ""),
                        source_generation=f"{row['current_attempt_generation']}:{generation}",
                        reason=reason_code, task_id=task_id)

                except Exception:  # noqa: BLE001 事件写失败不反噬
                    pass
            continue  # 权威终态 → 排除（自愈成功不驱动；失败保留诊断）
        if repo.has_active_exec_lock(str(row["agent_run_id"])):
            _add_deadline(deadline_out, time.time() + _EXEC_LOCK_REPROBE_SECONDS)
            continue  # worker 在跑 → 不催
        filtered.append(task_id)
    return filtered


# LLM: 用户 Esc / /interrupt 中断的执行代次（runtime_db.user_interrupt 事件，绑定 current_attempt_id）在续接窗口内
#   不算“任务终止”，账本自愈跳过它；窗口截止时刻进 deadline_out，判定缓存到点重算，过期后照原规则收口。
#   读不到事件按旧规则处理（返回 False）。只读 runtime_events。
# 函数用途: 判断一个已 cancelled 的主执行轮是否是用户中断、仍在可续接窗口内。
def _user_interrupt_still_resumable(repo: RuntimeRepository, row, deadline_out: list[float] | None) -> bool:
    try:
        resume_until = user_interrupt_resume_until(repo, row)
    except Exception:  # noqa: BLE001 读不到中断事实：按旧规则收口，不猜
        return False
    if resume_until <= time.time():
        return False
    _add_deadline(deadline_out, resume_until)
    return True


# LLM: 自愈收口原因只取结构化事实：带用户中断事件的（此时已过续接窗口）记 user_interrupt_expired，其余照旧
#   terminal_run_ledger_stale。读事件失败按旧原因。只读 runtime_events。
# 函数用途: 给账本自愈关 TaskRun 选择审计原因，区分“用户中断后没回来”和普通陈旧账本。
def _ledger_heal_reason(repo: RuntimeRepository, run_row) -> str:
    try:
        expired = user_interrupt_resume_until(repo, run_row) > 0
    except Exception:  # noqa: BLE001
        expired = False
    return "user_interrupt_expired" if expired else "terminal_run_ledger_stale"


# LLM: 普通停止把执行轮记成 cancelled，请求留在网关里，重启后由它自己续跑；只认这次执行自己记下的请求编号（接着旧任务问的一句，
#   编号与任务不同）。请求在处理中与排队之间换位，所以处理中看两次。只看默认的网关目录：另配 gateway_workspace 时按原规则收口。
# 函数用途: 判断被收回执行权的这次执行，它的请求是否还没有结束。
def _request_still_in_gateway(owner_home: Path, attempt) -> bool:
    owners = next((parent for parent in owner_home.parents if parent.name == "owners"), None)
    request_id = attempt and json.loads(attempt["metadata_json"]).get("request_stage_timing", {}).get("request_id")
    if owners is None or not request_id:
        return False
    from .gateway_parts.io import gateway_record_exists

    requests = owners / "local/main/workspace/runtime/services/gateway/requests"
    return any(gateway_record_exists(requests / place / f"{request_id}.json") for place in ("processing", "pending", "processing"))


# 被外面打断的一轮在收尾事件里写的原因：普通停机写异常名，更新交接写停放。孤儿回收和明确取消写的是别的原因。
_CUT_OFF_REASONS = frozenset({"InterruptedError", "gateway_restart_park"})


# LLM: 普通停机把正在跑的后台轮（例如汇总子代理的结果）记成 cancelled，叫它起来的唤醒仍在待办，重启后由它自己接着做；
#   旧版本停机留下的同样认，第一次升级就有用。只认当前代次自己的收尾事件；用户停止会先收掉任务链接或留下停止栅栏，
#   孤儿回收写的是别的原因，都按原规则收口。唤醒结案以后不再拦，任务照原规则收成取消。只读。
# 函数用途: 判断被停机打断的这次后台执行，叫它起来的唤醒是否还在排队。
def _cut_off_turn_has_wake(store, repo: RuntimeRepository, task_id: str, thread_id: str, run) -> bool:
    attempt_id = run["current_attempt_id"]
    stop = repo.runner_attempt_stop_status(run["run_id"], attempt_id)
    if stop is None or stop["stop_requested"]:
        return False
    ended = repo.events_for_agent_run(run["agent_run_id"], event_type="agent_run.completed", limit=1)
    if not ended or ended[0]["attempt_id"] != attempt_id or ended[0]["payload"].get("runtime_reason") not in _CUT_OFF_REASONS:
        return False
    return any(signal.root_task_id == task_id for signal in store.wakes.pending(limit=0, thread_id=thread_id))


# LLM: 扫描快照不是写权限；与执行器换代共用 task transition 锁，重新核对当前 attempt 与 Goal。
# 函数用途: 防止旧取消记录盖掉已续接的执行，或把有持续目标的一轮中断升级成整项任务取消。
def _project_task_ledger_terminal(
    owner_home: Path,
    repo: RuntimeRepository,
    task_id: str,
    run_row,
    link_path: Path | None,
    *,
    ledger_root: Path | None = None,
) -> bool:
    if link_path is None or not link_path.is_file():
        return False
    from .conversation.store import ConversationStore

    store = ConversationStore(link_path.parent.parent, initialize=False)
    with store.tasks.transition_guard(task_id, blocking=False):
        current = repo.main_agent_run_for_task(task_id)
        if current is None:
            return False
        fields = ("agent_run_id", "current_attempt_id", "current_attempt_generation", "status")
        if any(current[key] != run_row[key] for key in fields):
            return True  # 旧快照已失效；新执行负责后续投影。
        link = store.tasks.load(task_id)
        if link is None:
            return False
        if link.status == "interrupted":
            return True  # 用户可恢复中断不是取消任务。
        ledger = owner_home / "data" / "scheduler" / "store.json"
        if ledger.is_file() and task_id in json.loads(read_private_text(ledger))["runs"]:
            return True  # 重启收回了执行权的定时轮次还在调度账里：由调度重新领取并收口，不能当成取消。
        if _request_still_in_gateway(owner_home, repo.get_attempt(current["current_attempt_id"])):
            return True  # 重启打断的请求正排队等着续跑：由它自己接着做并收口，不能当成取消。
        if _cut_off_turn_has_wake(store, repo, task_id, link.thread_id, current):
            return True  # 停机打断的后台轮，叫它起来的唤醒还在排队：由它自己接着做并收口，不能当成取消。
        try:
            goal = (
                store.goals.load(link.thread_id, task_id=task_id)
                if store.storage.goal_path(link.thread_id).is_file() else None
            )
        except (KeyError, ValueError, OSError):
            return False  # Goal 记录存在但不可核对，不能把它猜成普通取消任务。
        if goal is not None and goal.task_id == task_id and goal.status == "active":
            return True  # 是否续跑只由原 Goal wake 决定，此处不新增唤醒。
        return _project_task_ledger_terminal_locked(
            owner_home, repo, task_id, run_row, link_path, ledger_root=ledger_root,
        )


# LLM: 调用方已持任务锁并核对当前代次；这里只投影真实任务取消，不决定是否恢复。
# 函数用途: 同步任务链接、归档和任务运行账本，保持原子换代之外的幂等收尾。
def _project_task_ledger_terminal_locked(
    owner_home: Path,
    repo: RuntimeRepository,
    task_id: str,
    run_row,
    link_path: Path | None,
    *,
    ledger_root: Path | None = None,
) -> bool:
    """R1-03 补漏 2：run 权威终态后把任务级账本投影终态（发现层自愈）。

    真机风暴根因：孤儿回收 tick settle run 终态（cancelled）后 state.json
    残留 RUNNING、link 残留 active、task_run 未 closeout → 发现层每 tick 写
    一条 status_conflict 诊断事件（每秒 2 条无限增长）。本函数一步闭环：
      ① link status → 'cancelled'（生命周期权威终态，保留其余字段）
      ② state.json → finish_run_workspace（权威终态写；身份从文件读，
         过 run_workspace.json 与 state.json 双重 identity 校验）
      ③ task_run → settle_task_run_terminal（closed_at CAS 幂等）
    三步全部成功 → True（不写诊断事件，风暴自然停）；任一步失败 → False
    （保留诊断事件可观测）。各步独立幂等：部分成功后下次 tick 继续收敛，
    且 link 已终态后该 task 不再进候选（诊断一次性/低频）。
    """
    if link_path is None or not link_path.is_file():
        return False
    try:
        link_payload = json.loads(read_private_text(link_path))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(link_payload, dict):
        return False
    # 旧数据分片回填尚未覆盖时保持关联原样；否则下一 tick 可能把先写出的
    # cancelled link 当成完成依据，绕过尚未定位/核实的 canonical state。
    if ledger_root is None:
        task_root = _task_root_for_link(owner_home, link_payload, task_id)
    else:
        from .conversation.task_locator import validate_task_location

        # 只修本轮读到的那份账本。锁内关联改指别处后不扩大搜索，也不写原来的目录。
        raw = link_payload.get("task_path")
        if raw and _discovery_state_path(owner_home, raw) != (*ledger_root.relative_to(owner_home).parts, "work", "state.json"):
            return False
        task_root = validate_task_location(owner_home, ledger_root, task_id)
    if task_root is None:
        return False
    tree = repo.preview_task_run_agent_tree(task_run_id=str(run_row["task_run_id"]))
    if not tree["eligible"]:
        return False  # UNKNOWN/活跃子树不得先写取消投影，再等待树收口。
    # ① link status → 'cancelled'（生命周期权威终态，保留其余字段）
    if str(link_payload.get("status") or "").strip().lower() == THREAD_TASK_LINK_ACTIVE_STATUS:
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            if str(data.get("status") or "").strip().lower() != THREAD_TASK_LINK_ACTIVE_STATUS:
                return data
            updated = dict(data)
            updated["status"] = "cancelled"
            return updated

        try:
            update_json_file_atomic(link_path, updater, require_existing=True)
        except (OSError, FileNotFoundError, TypeError):
            return False
    # ② state.json → finish_run_workspace（权威终态写；身份从文件读）
    try:
        identity = _read_json_object_at(task_root / "work" / "run_workspace.json")
        state = _read_json_object_at(task_root / "work" / "state.json")
        request = FinishRunWorkspaceRequest(
            root=task_root,
            request_id=str(identity.get("request_id") or "").strip(),
            run_id=str(
                identity.get("run_id") or state.get("primary_run_id") or ""
            ).strip(),
            task_id=str(
                identity.get("task_id") or state.get("task_id") or task_id
            ).strip(),
            status="CANCELLED",
            verification_status="UNVERIFIED",
            runtime_status="cancelled",
        )
        finished = finish_run_workspace(request)
    except Exception:  # noqa: BLE001 投影失败不反噬发现层
        return False
    if finished is None:
        return False
    projected = _read_json_object_at(task_root / "work" / "state.json")
    if str(projected.get("status") or "").strip().upper() != "CANCELLED":
        return False
    # ③ task_run 终态化（closed_at CAS 幂等；与 agent_run.completed 对称可审计）
    try:
        result = repo.settle_task_run_if_agent_tree_terminal(
            task_run_id=str(run_row["task_run_id"] or ""),
            task_id=task_id,
            operator="wake-discovery-ledger-heal",
            reason=_ledger_heal_reason(repo, run_row),
        )
    except Exception:  # noqa: BLE001
        return False
    return bool(result.get("settled")) or result.get("reason") == "already_terminal"


def _task_root_for_link(owner_home: Path, link_payload: dict, task_id: str) -> Path | None:
    """保留已核实的 task_path 快路；旧 link 通过有界 locator 延后回填。"""
    from .conversation.task_locator import resolve_task_location, validate_task_location

    task_path = link_payload.get("task_path")
    if task_path:
        candidate = validate_task_location(owner_home, task_path, task_id)
        if candidate is not None:
            return candidate
    located = resolve_task_location(owner_home, task_id)
    # partial 与 missing 都不能收口；partial 的耐久游标将在下次发现时继续，
    # 不将“本片没找到”伪装成不存在或已完成。
    return Path(located["path"]) if located["status"] == "found" else None


def _read_json_object_at(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(read_private_text(path))
    except (OSError, UnicodeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


_TASK_DISCOVERY_SCANS: OrderedDict = OrderedDict()
_TASK_DISCOVERY_SCAN_LOCK = threading.Lock()
_TASK_DISCOVERY_WORKSPACE = ("workspace", "runtime", "workspaces")


def _has_task_discovery_sources(home):
    return _is_folder(home / "tasks") or _is_folder(home / "runs")


@dataclass
class _ClosedLinks:
    """只证明本户本代关联目录中，游标以前的任务都已结束。"""

    receipt: tuple
    folder: tuple
    generation: tuple
    previous: dict | None
    cursor: dict = field(default_factory=dict)
    complete: bool = False

    # 函数用途: 游标和结束位一起校验，旧格式或局部损坏时重新按原预算取页。
    def payload(self, cursor, complete):
        body = {"schema": _OWNER_SCAN_RECEIPT_SCHEMA, "generation": list(self.generation),
                "cursor": cursor, "complete": complete}
        digest = hashlib.blake2b(json.dumps((self.receipt, body), sort_keys=True).encode(), digest_size=16)
        return {**body, "digest": digest.hexdigest()}

    # 函数用途: 只在整页都是已核实终态、游标仍属于这代目录时，用原游标锁提交。
    def save(self, home, deadline):
        updated = self.payload(self.cursor, self.complete)
        try:
            if _publish_scan_receipt(home, self.receipt, self.previous, updated, deadline=deadline):
                self.previous = updated
        except (OSError, ValueError) as exc:
            _link_receipt_error(home, self.receipt, exc)


# 函数用途: 游标坏了只影响重用，不能拦住后面的活任务。每户每类故障只报一次。
def _link_receipt_error(home, receipt, exc):
    path = home.joinpath(*receipt)
    if _OwnerHomeDiagnosticLedger.claim(f"link-receipt:{path}:{type(exc).__name__}"):
        _LOGGER.warning("OWNER_LINK_RECEIPT_UNAVAILABLE path=%s reason=%r 关联未改动，继续分页，请检查回执和目录权限",
                        path, exc)


# 函数用途: 两代关联写者都在原目录内原子换名。刚改过、带链接或缺少完整目录证据时仍逐条核实。
def _closed_links(home, directory, info):
    if info is None or not S_ISDIR(info.st_mode):
        return None
    return _closed_link_receipt(home, directory, _directory_metadata(info))


def _closed_link_receipt(home, directory, generation):
    if os.name == "nt" or not _directory_stamp_trusted(generation):
        return None
    relative = directory.relative_to(home)
    if relative.parts[:3] != _TASK_DISCOVERY_WORKSPACE:
        return None
    if not step_looks.directory_without_links(directory) and _owner_directory_status(home, directory) is None:
        return None
    name = hashlib.sha256(os.fsencode(relative)).hexdigest()
    receipt = (*_OWNER_SCAN_RECEIPT_DIR, f"links-{name}.json")
    try:
        old = _scan_receipt(home, receipt) if step_looks.entry_if_there(home.joinpath(*receipt)) is not None else None
    except (OSError, ValueError, RecursionError) as exc:
        _link_receipt_error(home, receipt, exc)
        return None
    coverage = _ClosedLinks(receipt, relative.parts, generation, old)
    if old and isinstance(old.get("cursor"), dict) and type(old.get("complete")) is bool:
        if old == coverage.payload(old["cursor"], old["complete"]):
            coverage.cursor, coverage.complete = old["cursor"], old["complete"]
    return coverage


# 函数用途: 已读到末页的终态目录只签目录代次，未完成的页绝不据此给整户签发安静结论。
def _task_entries_stamp(home, directory, deadline, sources):
    info = step_looks.entry_if_there(directory)
    coverage = _closed_links(home, directory, info)
    if coverage is not None and coverage.complete:
        return (_dir_own_signature(sources.see(directory)),)
    return _entries_stamp(directory, "", deadline, sources)


def _task_discovery_names(home, parts, *, coverage=None):
    directory = home.joinpath(*parts)
    info = step_looks.entry_if_there(directory)
    if info is None:
        return
    if S_ISDIR(info.st_mode):
        names = step_looks.names(directory, limit=STORAGE_LANE_SLICE_ENTRIES)
        if len(names) <= STORAGE_LANE_SLICE_ENTRIES:
            yield from names
            # 一圈可能分几拍走完，途中新放进来的不在这份名单里
            if _directory_metadata(info) != _retirement_source_stamp(directory, directory=True):
                raise BlockingIOError("owner task discovery directory changed")
            return
    generation = _retirement_source_stamp(directory, directory=True)
    if generation is None:
        return
    cursor = coverage.cursor if coverage is not None and coverage.generation == generation else {}
    changed = False
    while True:
        names, following, complete = directory_page(home, parts, cursor, STORAGE_LANE_SLICE_ENTRIES,
                                                   require_dir_fd=False)
        current = _retirement_source_stamp(directory, directory=True)
        if current is None or current[:2] != generation[:2]:
            raise BlockingIOError("owner task discovery directory replaced")
        yield from names
        # 同一目录里有新写入仍走完本圈，途中只采信正事实，不让持续写入饿死后面的记录。
        changed |= current != generation or generation != _retirement_source_stamp(directory, directory=True)
        # 单页目录保留逐文件戳，能看见小目录里不换名的手工恢复。
        if not changed and coverage is not None and coverage.generation == generation and (cursor or not complete):
            coverage.cursor, coverage.complete = following, complete
            yield coverage
        if complete:
            if changed:
                raise BlockingIOError("owner task discovery directory changed")
            return
        if not names and following == cursor:
            raise BlockingIOError("owner task discovery cursor stalled")
        cursor = following


def _task_discovery_paths(home, *, links):
    if links:
        for workspace in _task_discovery_names(home, _TASK_DISCOVERY_WORKSPACE):
            yield None
            if not _is_folder(home.joinpath(*_TASK_DISCOVERY_WORKSPACE, workspace)):
                continue
            folder = (*_TASK_DISCOVERY_WORKSPACE, workspace, "conversations", "tasks")
            directory = home.joinpath(*folder)
            coverage = _closed_links(home, directory, step_looks.entry_if_there(directory))
            if coverage is not None and coverage.complete:
                continue
            for name in _task_discovery_names(home, folder, coverage=coverage):
                if isinstance(name, _ClosedLinks):
                    yield name
                else:
                    yield (*folder, name) if name.endswith(".json") else None
    else:
        for family in ("runs", "tasks"):
            for date in _task_discovery_names(home, (family,)):
                yield None
                if not (home / family / date).is_dir():
                    continue
                for name in _task_discovery_names(home, (family, date)):
                    yield (family, date, name, "work", "state.json") if (home / family / date / name).is_dir() else None


@dataclass
class _TaskDiscoveryScan:
    generation: tuple
    link_paths: Iterator | None
    legacy_paths: Iterator | None = None
    links: dict = field(default_factory=dict)
    positive: tuple | None = None
    links_exhausted: bool = False
    incomplete: bool = False
    active: bool = False  # 本圈见过在册关联：结论还取决于任务账本，读源签名不覆盖那里
    # 工作区逐个读到末页才切换。记住最后一个未证目录即可，整户的未完成和活跃状态仍跨目录保留。
    unverified_folder: tuple | None = None
    retry_at: float = 0.0
    pending_path: tuple | None = None


def _read_discovery_task_authority(home, task_id, deadline):
    """只读最新主执行代次与精确执行锁，发现回执不能写终态。"""
    present = tuple(runtime_evidence_paths(home))
    if not present:
        return True
    if len(present) != 1:
        return None
    with _quiescent_probe_connection(home, deadline=deadline, database=present[0]) as conn:
        if conn is None:
            return None
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT ar.agent_run_id, ar.status FROM agent_runs ar "
            "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
            "WHERE t.task_id=? AND ar.role='main' AND +ar.parent_agent_run_id='' "
            "ORDER BY ar.created_at DESC LIMIT 1", (task_id,),
        ).fetchone()
        if row is None:
            return True
        if row["status"] in AGENT_RUN_TERMINAL_STATUSES:
            return False
        locked = conn.execute(
            "SELECT 1 FROM resource_locks WHERE canonical_scope=? AND lease_expires_at>?",
            (exec_lock_scope(row["agent_run_id"]), time.time()),
        ).fetchone()
        return None if locked else True


def _active_discovery_link(home, path, read, *, scan=None):
    # 小目录还逐个确认原地恢复。只记住已核对的终态，不缓存可执行的链接正文。
    if scan is not None:
        source = home.joinpath(*path)
        key = f"\0closed-link:{source}"
        known = _TASK_STATUS_CACHE.get(key)
        if known is not None and known == read.stamp(source):
            return None
    link = read.json_object(home, path)
    if scan is not None:
        if (link is None or link.get("task_id") != source.stem
                or not conversation_task_link_is_terminal(link.get("status"))):
            scan.unverified_folder = path[:-1]
        else:
            stamp = read.stamps[source, False]
            if cache_entry_trustworthy(max(stamp[2:4]) + step_looks.looked_ago_ns()):
                _TASK_STATUS_CACHE.put(key, stamp, size_bytes=len(key) + _TASK_STATUS_CACHE_ENTRY_OVERHEAD_BYTES)
    if link is not None and link.get("status") == THREAD_TASK_LINK_ACTIVE_STATUS:
        task_id = link.get("task_id")
        if isinstance(task_id, str) and task_id and task_id == Path(path[-1]).stem:
            return link
    return None


def _discovery_state_path(home, raw):
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        try:
            path = path.relative_to(home)
        except ValueError:
            return None
    if not path.parts or ".." in path.parts:
        return None
    return (*path.parts, "work", "state.json")


def _discovery_indexed_state_path(home, task_id, read):
    """定位投影只有正提示权；没有记录时保留旧目录续作。"""
    with read.locator_probe(home) as (conn, owner_id):
        if conn is None:
            return None
        for origin in ("publisher", "legacy"):
            rows = conn.execute(
                "SELECT path FROM task_refs WHERE owner_id=? AND task_id=? AND origin=? LIMIT 2",
                (owner_id, task_id, origin),
            ).fetchall()
            if rows:
                return _discovery_state_path(home, rows[0][0]) if len(rows) == 1 else None
    return None


def _discovery_state_matches(home, state, task_id):
    if state.get("task_id") != task_id:
        return False
    if not state.get("owner_id"):
        return True
    from .user_space.home_indexes import task_ref_lookup_scope

    return state["owner_id"] == task_ref_lookup_scope(home).owner_id


def _task_discovery_candidate(home, read, link_path, state_path, state=None):
    link = _active_discovery_link(home, link_path, read)
    if link is None:
        return False
    state = read.json_object(home, state_path) if state is None else state
    if (state is None or not _discovery_state_matches(home, state, link["task_id"])
            or str(state.get("status") or "").strip().upper() not in _UNFINISHED_RUN_STATUSES):
        return False
    authority = _read_discovery_task_authority(home, link["task_id"], read.deadline)
    read.verify()
    return authority


def _probe_task_discovery_page(home, scan, read):
    if scan.positive is not None:
        present = _task_discovery_candidate(home, read, *scan.positive)
        if present is not False:
            return present
        scan.positive = None
    if scan.retry_at > time.monotonic():
        return None
    while read.entries > 0:
        check_io_deadline(read.deadline)
        read.entries -= 1
        if scan.pending_path is None:
            if scan.links_exhausted and scan.legacy_paths is None:
                scan.retry_at = time.monotonic() + _HISTORY_REVERIFY_SECONDS
                scan.link_paths = _task_discovery_paths(home, links=True)
                scan.links_exhausted = False
                incomplete, scan.incomplete = scan.incomplete, False
                active, scan.active = scan.active, False
                unverified, scan.unverified_folder = scan.unverified_folder, None
                if active or unverified is not None:
                    _FACTS_UNSETTLED.set(True)
                return None if incomplete else False
            paths = scan.legacy_paths if scan.legacy_paths is not None else scan.link_paths
            try:
                path = next(paths)
            except StopIteration:
                if scan.legacy_paths is not None:
                    scan.legacy_paths = None
                    scan.links.clear()
                else:
                    scan.links_exhausted = True
                    if scan.links:
                        scan.legacy_paths = _task_discovery_paths(home, links=False)
                continue
            except (OSError, ValueError, TypeError, AttributeError, OverflowError, RuntimeError):
                # 抛异常的生成器已经关闭，不能在下一拍把它的终止当成正常 EOF。
                scan.link_paths = None
                raise
            if path is None:
                continue
            if isinstance(path, _ClosedLinks):
                if read.home is None and scan.unverified_folder != path.folder:
                    path.save(home, read.deadline)
                continue
            scan.pending_path = path
        path = scan.pending_path
        try:
            if scan.legacy_paths is not None:
                state = read.json_object(home, path)
                link_path = scan.links.get(state.get("task_id")) if state is not None else None
                if link_path is not None:
                    present = _task_discovery_candidate(home, read, link_path, path, state)
                    if present:
                        scan.positive = (link_path, path)
                        return True
                    scan.incomplete |= present is None
            elif (link := _active_discovery_link(home, path, read, scan=scan)) is not None:
                scan.active = True
                state_path = _discovery_state_path(home, link.get("task_path"))
                if state_path is None:
                    try:
                        state_path = _discovery_indexed_state_path(home, link["task_id"], read)
                    except (OSError, RuntimeError, sqlite3.Error):
                        check_io_deadline(read.deadline)
                        scan.incomplete = True
                if state_path is not None:
                    present = _task_discovery_candidate(home, read, path, state_path)
                    if present:
                        scan.positive = (path, state_path)
                        return True
                    scan.incomplete |= present is None
                authority = _read_discovery_task_authority(home, link["task_id"], read.deadline)
                if authority is None:
                    scan.incomplete = True
                elif authority:
                    scan.links.setdefault(link["task_id"], path)
                    if len(scan.links) >= STORAGE_LANE_SLICE_ENTRIES:
                        # 先核对本批旧账本，下一批从原链接生成器的后续位置接着读。
                        scan.legacy_paths = _task_discovery_paths(home, links=False)
        except BlockingIOError:
            raise
        except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error):
            # 到期重试同一位置，坏记录才让出本页后续健康候选。
            check_io_deadline(read.deadline)
            scan.incomplete = True
            if scan.legacy_paths is None:
                scan.unverified_folder = path[:-1]
        scan.pending_path = None
    return None


def _has_unfinished_task_ledger(home, *, deadline_out=None, read=None):
    """当前路径或旧目录按 owner/源代次续读，不在发现车道提交全树对账。"""
    if not _has_task_discovery_sources(home):
        return False
    if read is None:
        read = _RetirementRead(time.monotonic() + STORAGE_LANE_SLICE_MS / 1000)
    key = (threading.get_ident(), str(home))
    scan = None
    try:
        generation = tuple(read.stamp(home.joinpath(*parts), directory=True)
                           for parts in (_TASK_DISCOVERY_WORKSPACE, ("tasks",), ("runs",)))
        with _TASK_DISCOVERY_SCAN_LOCK:
            scan = _TASK_DISCOVERY_SCANS.pop(key, None)
        if scan is None or generation != scan.generation:
            scan = _TaskDiscoveryScan(generation, _task_discovery_paths(home, links=True))
        outcome = _probe_task_discovery_page(home, scan, read)
        if outcome is None:
            _add_deadline(deadline_out, time.time() + _EXEC_LOCK_REPROBE_SECONDS)
        return outcome
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, RuntimeError, sqlite3.Error) as exc:
        if isinstance(exc, BlockingIOError) and time.monotonic() < read.deadline:
            scan = None  # 代次已变化或原生游标失效，丢弃这份位置证明。
        return None
    finally:
        if scan is not None and scan.link_paths is not None:
            with _TASK_DISCOVERY_SCAN_LOCK:
                _TASK_DISCOVERY_SCANS[key] = scan
                while len(_TASK_DISCOVERY_SCANS) > _FACT_MAX_ENTRY_COUNT:
                    _TASK_DISCOVERY_SCANS.popitem(last=False)


# 函数用途: 这个路径是不是文件夹，跟着链接走；没变过的上级文件夹能回答时不再单独问。
def _is_folder(path: Path) -> bool:
    kind = step_looks.kind(path)
    return kind is not None and (S_ISDIR(kind) or S_ISLNK(kind) and path.is_dir())


# LLM: 规范位置是 workspace/runtime/workspaces/<slug>/conversations；直连、历史部署可能落在 conversations 或 data/conversations。
#   固定深度，不往下递归。签名和判定在同一步里各问一遍，看的是同一眼；这里只读，本线程不会在同一步里建出新的会话库。
# 函数用途: 磁盘上已有的会话库：每个工作区的，然后是主文件夹和 data 底下的。
def _store_folders(owner_home: Path) -> Iterator[Path]:
    workspaces = owner_home / "workspace/runtime/workspaces"
    try:
        names = step_looks.names(workspaces)
    except PermissionError:  # absent: 进不去的工作区目录照旧按没有会话库处理，权限一改它自己的时间就变
        names = ()
    for store in (*(workspaces / name for name in names), owner_home, owner_home / "data"):
        if _is_folder(store / "conversations"):
            yield store / "conversations"


# LLM: 类在第一次用到时就整批启用，启用了不等于有东西；一行都没有的会话库没有什么可唤醒、可核对的。
# 函数用途: 主文件夹底下的会话库在库里有没有记录。
def _has_direct_store_rows(owner_home: Path, families: Sequence[str]) -> bool:
    names = [f"user_{family}" for family in families if kept_files.is_family_marked(owner_home, FAMILIES[f"user_{family}"])]
    if not names:
        return False
    with kept_files.read_connection(owner_home, scope="user") as conn:
        return any(conn.execute("SELECT 1 FROM kept_files WHERE family=? LIMIT 1", (name,)).fetchone() for name in names)


def _store_roots(owner_home: Path, *, probe_db: bool = True):
    from .user_space.kept_file_families import _valid_wildcard_value

    seen: set[Path] = set()
    for found in _store_folders(owner_home):
        seen.add(found)
        yield found
    if not probe_db:
        return
    err_cb = _DISCOVERY_DB_ERROR_HANDLER.get()
    try:
        with kept_files.readonly_probe_scope(owner_home, scope="user"):
            direct_conv = owner_home / "conversations"
            families = ("conv_thread", "wake_urgent", "wake_normal", "wake_handled", "wake_dedupe")
            if direct_conv not in seen and _has_direct_store_rows(owner_home, families):
                kept_files.verify_directory_path(owner_home, direct_conv)
                seen.add(direct_conv)
                yield direct_conv
            for family in families:
                for ws_name in kept_files.probe_wildcard_prefixes(owner_home, f"user_ws_{family}"):
                    if not _valid_wildcard_value(ws_name):
                        raise ValueError("invalid conversation workspace component")
                    ws_conv = owner_home / "workspace" / "runtime" / "workspaces" / ws_name / "conversations"
                    if ws_conv not in seen:
                        kept_files.verify_directory_path(owner_home, ws_conv)
                        seen.add(ws_conv)
                        yield ws_conv
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
        if err_cb is not None:
            err_cb(exc)
        else:
            _report_owner_wake_runtime_db_unreadable(owner_home, exc)


# LLM: Passive clients and wake discovery must share the same finite set of existing conversation
# layouts. This helper never creates paths, follows no recursive glob, and receives an already
# authenticated exact owner home from its caller.
#   S4-5n2：去重键经 resolve_directory_cached 取规范路径（与 resolve(strict=False) 同值，可证明未变时复用），
#   冷通知轮询不再对每个会话库逐级 lstat。
# 函数用途: 列出某个 owner 家目录中已存在的会话库，供重启恢复和冷通知重放共用。
def existing_conversation_store_roots(owner_home: str | Path) -> tuple[Path, ...]:
    resolved_home = Path(owner_home)
    unique: dict[str, Path] = {}
    for store_root in _store_roots(resolved_home):
        # 实体候选已筛过目录；库内根已用同户家族键和原有路径验证确认，不要求实体叶还在。
        unique.setdefault(str(resolve_directory_cached(store_root)), store_root)
    return tuple(unique[key] for key in sorted(unique))


def _source_recovery_blocked(owner_home: Path | None, payload: dict) -> bool:
    if owner_home is None:
        return False
    database = runtime_db_path(owner_home)
    task_id = str(payload.get("root_task_id") or payload.get("task_id") or "")
    in_probe, conn = kept_files.current_readonly_probe_connection(owner_home, scope="user")
    if in_probe:
        if conn is None:
            return False
        repo = RuntimeRepository(database, read_only=True, existing_only=True)
        return not repo._recovery_eligibility_conn(conn, task_id)["eligible"]
    if not database.is_file():
        return False
    return RuntimeRepository(str(database), read_only=True).main_agent_recovery_block_for_task(task_id) is not None


_OWNER_SCAN_RECEIPT_DIR = ("cache", "owner_wake_scan")
_OWNER_SCAN_RECEIPT_SCHEMA = "owner-wake-scan.v1"

# 首片写回被预算打断时的单次交接；只保留最近 16 份短游标（合计至多 256 KiB 正文），不持有 owner。
_INTERRUPTED_SOURCE_COUNT = 16
# 单份交接游标的 JSON 编码上限，超限时不在内存保留。
_INTERRUPTED_SOURCE_BYTES = 16 * 1024
_INTERRUPTED_SOURCES: OrderedDict[tuple[str, str], tuple[float, bytes]] = OrderedDict()


def _remember_interrupted_source(home, source, following):
    """没有落盘过的首片仍是未决，不借新预算重试写盘；热进程下一次可接上。"""
    encoded = json.dumps(following, allow_nan=False).encode()
    if len(encoded) > _INTERRUPTED_SOURCE_BYTES:
        return
    key = str(home), source
    until = time.monotonic() + _EXEC_LOCK_REPROBE_SECONDS
    with _OWNER_FACT_LOCK:
        _INTERRUPTED_SOURCES[key] = (until, encoded)
        _INTERRUPTED_SOURCES.move_to_end(key)
        if len(_INTERRUPTED_SOURCES) > _INTERRUPTED_SOURCE_COUNT:
            _INTERRUPTED_SOURCES.popitem(last=False)


def _take_source_receipt(home, source, stored, stamp):
    """磁盘优先。交接只用一次，只认同进程、同排程代次；目录代次和已读到点仍由原续页协议校验。"""
    if not _INTERRUPTED_SOURCES:
        return stored
    with _OWNER_FACT_LOCK:
        handoff = _INTERRUPTED_SOURCES.pop((str(home), source), None)
    if stored is not None or handoff is None or time.monotonic() >= handoff[0]:
        return stored
    resumed = json.loads(handoff[1])
    return resumed if resumed["stamp"] == stamp else None


def _scan_receipt(home, parts):
    raw = read_bytes_beneath(home, parts, max_bytes=STORAGE_LANE_SLICE_BYTES)
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if isinstance(payload, dict) and payload.get("schema") == _OWNER_SCAN_RECEIPT_SCHEMA:
        return payload
    return None


class _ScanPublicationExpired(BlockingIOError):
    """仅限准入或提交的原有预算检查超时；文件读写错误或 CAS 丢失不交接。"""


def _check_scan_publish_deadline(deadline):
    try:
        check_io_deadline(deadline)
    except BlockingIOError as exc:
        raise _ScanPublicationExpired from exc


def _publish_scan_receipt(home, parts, expected, updated, *, deadline):
    if updated == expected:
        return True
    _check_scan_publish_deadline(deadline)
    data = json.dumps({**updated, "schema": _OWNER_SCAN_RECEIPT_SCHEMA}, allow_nan=False).encode()
    if len(data) > STORAGE_LANE_SLICE_BYTES:
        raise ValueError("owner scan receipt exceeds bounded size")
    os.close(open_directory_beneath(home, parts[:-1], create=True))
    with locked_private_directory(
        home, lock_name=".cursor.lock", relative_parts=parts[:-1],
        wait_check=lambda: _check_scan_publish_deadline(deadline),
    ):
        if _scan_receipt(home, parts) == expected:
            _check_scan_publish_deadline(deadline)
            write_bytes_atomic_beneath(home, parts, data)
            return True
    return False


def _directory_cursor_next(home, parts, page, limit):
    if page.get("pending") or page.get("eof"):
        return page
    target = Path(home).joinpath(*parts)
    if resolve_kept_dir_ref(target) is not None:
        names, cursor, eof = kept_files.probe_dir_page(
            target, page.get("cursor", {}), limit, on_db_error=_DISCOVERY_DB_ERROR_HANDLER.get(),
        )
        return {"cursor": cursor, "pending": names, "eof": eof}
    names, cursor, eof = directory_page(
        home, parts, page.get("cursor", {}), limit, require_dir_fd=False,
    )
    return {"cursor": cursor, "pending": names, "eof": eof}


def _validated_directory_cursor(page):
    if not isinstance(page, dict):
        raise ValueError("owner scan cursor is not an object")
    pending = page.get("pending", [])
    cursor = page.get("cursor", {})
    if (not isinstance(pending, list) or len(pending) > STORAGE_LANE_SLICE_ENTRIES
            or any(type(name) is not str or not name or name in {".", ".."}
                   or any(ch in name for ch in ("/", chr(92), chr(0))) for name in pending)
            or not isinstance(cursor, dict)
            or type(page.get("eof", False)) is not bool):
        raise ValueError("invalid owner scan cursor")
    return page


def _wake_source_json(path, owner_home=None):
    target = Path(path)
    if resolve_kept_path(target) is not None:
        raw = kept_files.probe_read_bytes(
            target, max_bytes=STORAGE_LANE_SLICE_BYTES, on_db_error=_DISCOVERY_DB_ERROR_HANDLER.get(),
        )
        if raw is None:
            raise FileNotFoundError(target)
        return json.loads(raw.decode("utf-8"))
    root = target.parent if owner_home is None else Path(owner_home)
    raw = read_bytes_beneath(root, target.relative_to(root).parts, max_bytes=STORAGE_LANE_SLICE_BYTES)
    if raw is None:
        raise FileNotFoundError(target)
    return json.loads(raw.decode("utf-8"))


def _wake_record_matches(owner_home, path):
    if not path.name.endswith(".json"):
        return False
    try:
        payload = _wake_source_json(path, owner_home)
        if not isinstance(payload, dict):
            raise ValueError(f"wake record must be an object; actual_type={type(payload).__name__}")
    except (OSError, ValueError) as exc:
        _FACTS_UNSETTLED.set(True)
        # 单条坏来源只保留待核，不得吞掉同页其它准确唤醒；复用有界诊断去重。
        if _OwnerHomeDiagnosticLedger.claim(f"wake-unreadable:{path}:{type(exc).__name__}"):
            detail = (exc.msg if isinstance(exc, json.JSONDecodeError) else
                      exc.reason if isinstance(exc, UnicodeError) else
                      exc.strerror if isinstance(exc, OSError) else str(exc))
            _LOGGER.warning(
                "OWNER_WAKE_RECORD_UNREADABLE path=%s error_type=%s reason=%s line=%s column=%s side_effects=not_started "
                "next_action=保留并核对该记录，同页健康唤醒继续发现", path, type(exc).__name__, detail,
                getattr(exc, 'lineno', None), getattr(exc, 'colno', None),
                extra={"owner_wake_diagnostic": {"code": "OWNER_WAKE_RECORD_UNREADABLE",
                    "path": str(path), "error_type": type(exc).__name__, "reason": detail,
                    "line": getattr(exc, 'lineno', None), "column": getattr(exc, 'colno', None),
                    "side_effects": "not_started", "next_action": "核对或修复该记录；健康唤醒继续发现"}},
            )
        return False
    return not _source_recovery_blocked(owner_home, payload)


def _has_pending_wake_signal(store_root: Path, *, owner_home=None, deadline_out=None) -> bool | None:
    partial = False
    # 分页要看到本页已读退避的到点时刻，调用方不收集时也要有地方记。
    dues = [] if deadline_out is None else deadline_out
    probe_ctx = (
        kept_files.readonly_probe_scope(Path(owner_home), scope="user")
        if owner_home is not None
        else ExitStack()
    )
    with probe_ctx:
        for kind in ("urgent", "normal"):
            directory = store_root / "wake_queue" / kind
            if owner_home is None:
                dir_ref = resolve_kept_dir_ref(directory)
                if dir_ref is not None:
                    try:
                        names, _cur, _eof = kept_files.probe_dir_page(directory, {}, 1)
                        if names:
                            return True
                        continue
                    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):  # absent: isolated store_root probe treats unreadable source as non-matching
                        continue
                try:
                    with os.scandir(directory) as entries:
                        if any(entry.name.endswith(".json") for entry in entries):
                            return True
                except FileNotFoundError:  # absent: isolated store_root has no legacy wake_queue directory
                    continue
                except (OSError, ValueError):  # absent: isolated store_root probe treats unreadable directory as non-matching
                    continue
            else:
                matched, complete = _recovery_source_page(
                    owner_home, directory, dues, store_root=store_root, recheck_wake=True,
                    matches=lambda path: _wake_record_matches(owner_home, path)
                    and not _wake_backoff_waits(owner_home, path, dues),
                )
                if matched:
                    return True
                partial |= not complete
    return None if partial else False


def _has_enabled_progress_policy(
    store_root: Path,
    *,
    deadline_out: list[float] | None = None,
    owner_home=None,
) -> bool | None:
    """只接受已到期、未被恢复条件阻塞的策略，并记录最早的未来到期点。"""
    now = time.time()
    upcoming: list[float] = []
    directory = store_root / "progress_policies"

    def matches(path):
        if path.suffix != ".json" or not _policy_due(path, now, deadline_out=upcoming, owner_home=owner_home):
            return False
        if owner_home is None:
            return True
        try:
            payload = _wake_source_json(path, owner_home)
            return not _source_recovery_blocked(owner_home, payload)
        except (OSError, ValueError):
            _FACTS_UNSETTLED.set(True)
            return False

    if owner_home is None:
        matched, complete = any(matches(path) for path in directory.glob("*.json")), True
    else:
        matched, complete = _recovery_source_page(owner_home, directory, upcoming, store_root=store_root,
                                                  matches=matches)
    if upcoming:
        _add_deadline(deadline_out, min(upcoming))
    return True if matched else (False if complete else None)


# 函数用途: 磁盘上的一个来源文件夹没有，或者是空的，这一页就没有什么可读；链接和别的东西交给逐页读的一侧拒绝。
def _is_empty_folder(directory: Path) -> bool:
    if resolve_kept_dir_ref(directory) is not None:
        return False
    try:
        kind = step_looks.kind(directory)
        return kind is None or S_ISDIR(kind) and not step_looks.names(directory, limit=STORAGE_LANE_SLICE_ENTRIES)
    except OSError:  # absent: 看不了就不是空闲的证据，由逐页读的一侧给出未知
        return False


def _recovery_source_page(home, directory, deadline_out, *, matches, store_root, recheck_wake=False):
    """读取一页，保存首个正事实之后尚未消费的目录项。

    ``matches`` 把已读未命中来源的未来到点时刻记进 ``deadline_out``。续页回执带着其中最早者和
    日程凭据（同 owner_wake_schedule）：到点或本进程又写过这个根即从头重读，已读的退避不算结案。
    别的进程（含重启前）写下的凭据看不到它之后的写入，那时沿用目录代次，续页照常跨重启。"""
    home, directory = Path(home), Path(directory)
    matched = False
    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    seen = 0 if deadline_out is None else len(deadline_out)
    if _is_empty_folder(directory):
        return False, True
    try:
        parts = directory.relative_to(home).parts
        generation = _pending_source_stamp(directory)
        if generation is None:
            return False, True
        # 先取凭据再读目录：读期间的同进程写入只会让下一片从头重读。
        stamp = list(pending_schedule_stamp(store_root))
        source = hashlib.sha256(os.fsencode(str(Path(*parts)))).hexdigest()
        receipt_path = (*_OWNER_SCAN_RECEIPT_DIR, source + ".json")
        stored = _scan_receipt(home, receipt_path)
        old = _take_source_receipt(home, source, stored, stamp)
        if old and old.get("page"):
            _FACTS_UNSETTLED.set(True)
        page, witness, due = {}, None, None
        held = old.get("stamp") if old else None
        written = isinstance(held, list) and held[:2] == stamp[:2] and held != stamp
        if old and old.get("generation") == generation and not written:
            try:
                saved = dict(_validated_directory_cursor(old.get("page")))
                kept = None if old.get("due") is None else float(old["due"])
                if kept is not None and not time.time() < kept < math.inf:
                    raise ValueError("owner scan cursor passed a consumed due time")
                if recheck_wake and "witness" in saved:
                    _validated_directory_cursor({"pending": [saved["witness"]]})
                    witness = saved.pop("witness")
                page, due = saved, kept
            except (ValueError, TypeError):
                pass
        # 先推进原页；为上次的正事实留一个复核名额。锁文件不构成未读信号。
        page = _directory_cursor_next(home, parts, page, 63 if witness else 64)
        pending = page["pending"]
        if recheck_wake:
            pending = [name for name in pending if name.endswith(".json")]
        for index, name in enumerate(pending):
            if index and time.monotonic() + 0.005 >= deadline:
                pending = pending[index:]
                break
            if name == witness:
                witness = None
            if matches(directory / name):
                matched = True
                witness = name
                pending = pending[index + 1:]
                break
        else:
            pending = []
        # 读过不等于结案。尾页没有新命中时，仍须用当前恢复状态和尝试账复核原件。
        if not matched and witness:
            matched = matches(directory / witness)
        if generation != _pending_source_stamp(directory):
            raise BlockingIOError("owner wake directory generation changed")
        # 本片已读未命中来源的到点时刻（matches 已记进 deadline_out）并上回执带来的。
        consumed = [moment for moment in deadline_out[seen:] if math.isfinite(moment)] if deadline_out else []
        if due is not None:
            consumed.append(due)
        complete = page["eof"] and not pending
        if not complete:
            _FACTS_UNSETTLED.set(True)
        if old is not stored and list(pending_schedule_stamp(store_root)) != stamp:
            raise BlockingIOError("owner wake schedule changed during recovery")
        if not complete or (old and old.get("page")):
            next_page = {} if complete else {**page, "pending": pending}
            if recheck_wake and matched:
                next_page["witness"] = witness
            following = {"schema": _OWNER_SCAN_RECEIPT_SCHEMA}
            if next_page:
                following.update(generation=generation, stamp=stamp, page=next_page)
                if consumed:
                    following["due"] = min(consumed)
            try:
                published = _publish_scan_receipt(
                    home, receipt_path, stored, following, deadline=max(deadline, time.monotonic() + 0.005),
                )
            except _ScanPublicationExpired:
                if stored is None and not complete:
                    _remember_interrupted_source(home, source, following)
                raise
            # 热交接同样在原游标锁内比较并发布（完成也写空页），不能跨过已完成或刚出现的赢家。
            if old is not stored and (not published or list(pending_schedule_stamp(store_root)) != stamp
                                      or generation != _pending_source_stamp(directory)):
                raise BlockingIOError("owner wake handoff lost its source")
        if complete:
            # 前几片读过的退避只在回执里：结论也只到它为止。
            if due is not None:
                _add_deadline(deadline_out, due)
            return matched, True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, sqlite3.Error):
        # 不完整的游标不提供静默证据。已核实的正事实仍会沿原消费入口再验。
        pass
    _add_deadline(deadline_out, time.time() + 1.0)
    return matched, False


def _policy_due(path: Path, now: float, *, deadline_out: list[float] | None = None, owner_home=None) -> bool:
    """单条 policy 是否到期。

    LLM: ``deadline_out`` 只在"已启用但尚未到期"时追加 next_due_at(该时刻结论会翻转);
    坏 JSON / enabled=false / 无 next_due_at 都不产生时间边界(它们的翻转只由文件变化驱动)。
    """
    try:
        payload = _wake_source_json(path, owner_home)
    except (OSError, UnicodeError, ValueError):
        _FACTS_UNSETTLED.set(True)
        return False
    if not isinstance(payload, dict) or not bool(payload.get("enabled", True)):
        return False
    next_due = payload.get("next_due_at")
    if next_due is None:
        # 无到期时间的旧格式:视为到期交 runtime 裁决,不静默丢弃
        return True
    try:
        due = float(next_due) <= now
    except (TypeError, ValueError):
        return True
    if not due:
        _add_deadline(deadline_out, float(next_due))
    return due


def _identity(provider: str, owner_kind: str, owner_id: str) -> Any:
    from .user_space.owner_resolver import OwnerIdentity

    if owner_kind == "group":
        return OwnerIdentity.provider_group(provider, owner_id)
    return OwnerIdentity.provider_user(provider, owner_id)


__all__ = [
    "OwnerHomeDiscoveryPage",
    "OwnerHomeDiscoveryTarget",
    "OwnerWakeCursor",
    "OwnerWakeDiscoveryPage",
    "OwnerWakeSeedPage",
    "discover_owner_home_page",
    "discover_wake_pending_owner_page",
    "discover_wake_pending_owners",
    "existing_conversation_store_roots",
    "seed_registry_from_disk",
    "seed_registry_page_from_disk",
]
