# LLM: preflight 先解析 canonical thread；车道内原读取后可执行内部观察钩子，再按 repair、索引、Compact、历史、任务取快照。
# 同片展示和延迟Compact来源只在原请求内存传递；defer只跳过摘要和提交，不跳过repair、索引及作用域读取。
# 请求只读核对已提交覆盖。后台按线程追平索引和补交正文，旧格式包仍按 owner 独占迁移。
# 模块用途: 准备会话与目录事实并冻结同源压缩历史；补交历史、索引与模型调用保持原权限。
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, MutableMapping
from concurrent.futures import wait as wait_futures
from contextlib import closing, contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from hashlib import sha256
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.fast_dataclass import fast_frozen
from ..common.json_io import locked_json_path
from ..common.step_looks import entry, remember_record, require_owner_directory, step_real_path
from ..concurrency.daemon_executor import job_result
from ..concurrency.interrupt import is_interrupted
from ..contracts.subagent_completion import (
    CONVERSATION_SUBAGENT_COMPLETIONS_SCHEMA_VERSION,
    DEFAULT_VISIBLE_SUBAGENT_COMPLETION_COUNT,
    subagent_completion_context_from_observations,
)
from ..conversation import history_projection, transcript_generation
from ..conversation.compact import (
    ConversationCompactOptions,
    ConversationScope,
    GatewayCompactLoadPlan,
    conversation_scope,
    load_conversation_compact_source,
    prepare_conversation_context,
)
from ..conversation.compact_projection import ConversationCompactSource
from ..conversation.compact_provider_surface import ConversationCompactModelSurface
from ..conversation.compact_scope import THREAD_COMPACT_SCOPE
from ..conversation.compact_summary_view import AppliedCompactContext, resolve_compact_summary_view
from ..conversation.history_seed import ConversationHistorySource, freeze_history_source
from ..conversation.learning_source import (
    thread_source_projection,
    unknown_projection,
    user_dialogue_projection,
)
from ..conversation.models import PREVIOUS_USER_TURN_PREVIEW_MAX_CHARS, PreviousUserTurn
from ..conversation.verbose import effective_verbose_level, initial_verbose_settings
from ..io.history_maintenance import (
    HISTORY_REPAIR_LOCK as _HISTORY_REPAIR_LOCK,
)
from ..io.history_maintenance import (
    HISTORY_REPAIR_PARALLELISM as _HISTORY_REPAIR_PARALLELISM,
)
from ..io.history_maintenance import (
    HISTORY_REPAIR_RUNNING as _HISTORY_REPAIR_RUNNING,
)
from ..io.history_maintenance import (
    HISTORY_REPAIR_WORKERS as _HISTORY_REPAIR_WORKERS,
)
from ..io.sqlite_pool import dispatch_waiting_checkpoint, wal_checkpoint_active
from ..io.sqlite_scope import sqlite_connection_factory
from ..memory_store.learning_exclusions import (
    curator_learning_exclusions,
    thread_is_excluded,
)
from ..path_access_policy import owner_home_by_layout
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from ..runtime_errors import DataCorruptionError, runtime_error_report
from . import request_binding, request_history
from .history_ledger import (
    GatewayHistoryLedger,
    HistoryLedgerChanged,
    is_owner_gateway_history_marked,
    read_runtime_gateway_history_state,
    resolve_gateway_history_owner_scope,
)
from .request_owner_binding import MANAGED_BUSINESS_INGRESS_KEY
from .stream_events import CONTEXT_USAGE_SCHEMA
from .workspace_scope import gateway_request_workspace_scope, path_is_within

if TYPE_CHECKING:
    from ...core import SimpleAgent
    from .logging import RequestIndexRows


logger = logging.getLogger(__name__)


# 上下文最近任务工作区最多保留 4 个：只给模型最近几个可续做的现场。
_MAX_RECENT_TASK_WORKSPACES_COUNT = 4
# 会话历史修复队列和有限诊断记录分别可保留的条目上限。
_HISTORY_REPAIR_LIMIT = 1024
# 快速重查每片最多处理的等待提示数，持久索引的兜底页面独立限流。
HISTORY_WAIT_SIGNAL_PAGE = 8
# 对话历史一次修复切片可检查的记录条数。
_HISTORY_REPAIR_ENTRIES = 128
# 会话历史一次修复切片的时间预算。
_HISTORY_REPAIR_SLICE_SECONDS = 0.1
# 读取会话记账文件与账本连接时采用的短等待预算。
_LEDGER_READ_TIMEOUT_SECONDS = 0.02


class _HistoryRepairHeap(MutableMapping):
    """由原队列锁保护；每键一个堆位，覆写重排而不积累过期节点。"""

    def __init__(self):
        self._rows = {}
        self._order = []
        self._positions = {}
        self._serial = 0

    def __len__(self):
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __getitem__(self, key):
        return self._rows[key]

    def _place(self, index, entry):
        self._order[index] = entry
        self._positions[entry[2]] = index

    def _restore(self, index, entry):
        heap = self._order
        while index and heap[(index - 1) // 2] > entry:
            parent = (index - 1) // 2
            self._place(index, heap[parent])
            index = parent
        while 2 * index + 1 < len(heap):
            child = 2 * index + 1
            if child + 1 < len(heap) and heap[child + 1] < heap[child]:
                child += 1
            if heap[child] >= entry:
                break
            self._place(index, heap[child])
            index = child
        self._place(index, entry)

    def __setitem__(self, key, row):
        # 立即作业用本次入队时刻排序，持续新入队不能挤掉已经到期的旧重试。
        self._serial += 1
        entry = (row[2] or time.monotonic(), self._serial, key)
        self._rows[key] = row
        index = self._positions.get(key)
        if index is None:
            index = len(self._order)
            self._order.append(entry)
        self._restore(index, entry)

    def __delitem__(self, key):
        del self._rows[key]
        index = self._positions.pop(key)
        last = self._order.pop()
        if index < len(self._order):
            self._restore(index, last)

    def next_due(self):
        return self._order[0][0] if self._order else None

    def take(self, maximum, now, running):
        # 同键在途至多占满并行槽数，暂时越过它们再原序归还。
        jobs, blocked = [], []
        while self._order and len(jobs) < maximum and self._order[0][0] <= now:
            entry = self._order[0]
            key = entry[2]
            row = self.pop(key)
            if key in running:
                blocked.append((entry, row))
            else:
                jobs.append((key, row[0], row[1]))
        for entry, row in blocked:
            self._rows[entry[2]] = row
            self._order.append(entry)
            self._restore(len(self._order) - 1, entry)
        return jobs


class _HistoryRepairQueue(_HistoryRepairHeap):
    """只在原锁内移动堆位。优先级跟随原库和线程，不覆盖作业自己的重试时刻。"""

    def __init__(self):
        super().__init__()
        self._foreground = _HistoryRepairHeap()
        self._demand = set()
        self._waiting = {}
        self._signals = {}
        self._signals_count = 0

    def __len__(self):
        return super().__len__() + len(self._foreground)

    def __iter__(self):
        return chain(super().__iter__(), self._foreground)

    def __getitem__(self, key):
        return self._foreground[key] if key in self._demand else super().__getitem__(key)

    def __setitem__(self, key, row):
        if key in self._demand:
            self._foreground[key] = row
        else:
            super().__setitem__(key, row)

    def __delitem__(self, key):
        if key in self._demand:
            del self._foreground[key]
        else:
            super().__delitem__(key)

    def prioritize(self, key, pending_path=None):
        if key in self._rows:
            row = self._rows[key]
            super().__delitem__(key)
            self._foreground[key] = row
        self._demand.add(key)
        if pending_path is not None:
            # 同一线程正常只有一个占道者。旧记录并发时只留一页提示，其余由持久游标重建。
            waiting = self._waiting.setdefault(key, {})
            if len(waiting) < HISTORY_WAIT_SIGNAL_PAGE:
                waiting[pending_path] = None

    def signal(self, path, *, retried=False):
        if path is not None and self._signals_count < _HISTORY_REPAIR_LIMIT:
            bucket = self._signals.setdefault(path.parent, OrderedDict())
            if path not in bucket:
                bucket[path] = retried
                self._signals_count += 1

    def take_signal(self, inbox):
        bucket = self._signals.get(inbox)
        if not bucket:
            return None
        item = bucket.popitem(last=False)
        if not bucket:
            del self._signals[inbox]
        self._signals_count -= 1
        return item

    def signals_pending(self, inbox):
        return inbox in self._signals

    def completed(self, key):
        if key not in self._foreground:
            self._demand.discard(key)
            for path in self._waiting.pop(key, ()):
                self.signal(path)

    def next_due(self):
        return min((due for due in (self._foreground.next_due(), super().next_due())
                    if due is not None), default=None)

    def take(self, maximum, now, running):
        # 一批有多个槽且普通作业到期时留一个，避免连续大库追赶饿死维护。
        due = super().next_due()
        reserve = int(maximum > 1 and due is not None and due <= now)
        jobs = self._foreground.take(maximum - reserve, now, running)
        jobs.extend(super().take(maximum - len(jobs), now, running))
        if reserve and len(jobs) < maximum:
            jobs.extend(self._foreground.take(maximum - len(jobs), now, running))
        return jobs


_HISTORY_REPAIR_QUEUE = _HistoryRepairQueue()
_HISTORY_REPAIR_FAILURES: OrderedDict[tuple[str, str], tuple[str, tuple]] = OrderedDict()
_HISTORY_REPAIR_WAKE: set = set()
# 当前线程是否正在池工位上跑修复作业：池内作业不能再等同一个池（池满时会互等死锁）。
_HISTORY_REPAIR_IN_POOL = threading.local()
_HISTORY_LEGACY_VERIFIED: OrderedDict[str, tuple] = OrderedDict()
_HISTORY_REPAIR_IDLE = threading.Condition(_HISTORY_REPAIR_LOCK)

# 只用于表达读取窗口范围的提示码，不算上下文降级，不触发 GATEWAY_CONTEXT_DEGRADED 告警。
_COVERAGE_ONLY_WARNINGS = frozenset({"task_context_window"})

# 会话上下文准备总耗时达到或超过该毫秒数时记录慢准备警告日志（1 秒）。
_CONTEXT_PREP_SLOW_LOG_MS = 1000
# Compact 加载的三个子段名（IC-R3-TIMELINE-STEPS 合同键，按 compact_load 之后的顺序写入 context_prep_steps_ms）。
_COMPACT_LOAD_PART_NAMES = ("compact_read_file", "compact_parse", "compact_index_query")


# LLM: 当前请求持有同一个 agent、队列记录与流 sink；字段只传递已解析输入，不创建存储或执行权。
# 类用途: 将请求路径、身份与计时容器交给编排、绑定和历史组件，保证它们操作同一轮。
@dataclass(frozen=True)
class GatewayAskRunContext:
    agent: SimpleAgent
    request: dict
    request_path: Path
    response_path: Path
    request_id: str
    on_chunk: object
    stages: dict[str, object] | None = None
    # Identity only, local to the pre-lane handoff. History is reloaded under the actual claim.
    resolved_preflight: GatewayConversationContext | None = field(default=None, kw_only=True, repr=False)
    defer_unfinished_assistant: Callable[[Callable[[dict, bool], None]], None] | None = field(
        default=None, kw_only=True, repr=False,
    )
    # 检索库的行跟着提问和完成审计这两次写走；没有攒的地方（直接调用的入口）就当场写。
    index_rows: RequestIndexRows | None = field(default=None, kw_only=True, repr=False)


# 只留不可变的车道定位信息。跨 owner 共享解析结果，绝不保存正文或会话解析结果。
_ADMITTED_LANES: OrderedDict[Path, tuple] = OrderedDict()


def _admitted_lane(row, request_id):
    from .request_owner_binding import frozen_request_owner

    if (not row or row.get("id") != request_id or row.get("kind", "ask") != "ask"
            or row.get("cancel_requested") or row.get("request_identity_error")
            or row.get("status") != "processing" or row.get("turn_phase") != "open"):
        return ()
    try:
        owner = frozen_request_owner(row)
    except DataCorruptionError:
        return ()
    if owner is None:
        return ()
    claim = row.get("conversation_claim")
    if claim is not None:
        if (isinstance(claim, dict) and claim.get("schema_version") == "gateway_conversation_claim.v1"
                and claim.get("request_id") == request_id and claim.get("task_id") == f"gateway:{request_id}"
                and isinstance(claim.get("thread_id"), str) and claim["thread_id"]):
            return owner, claim["thread_id"], ()
        return ()
    conversation = row.get("conversation")
    if not isinstance(conversation, dict):
        return ()
    thread = conversation.get("thread_id")
    if thread:
        return (owner, thread, ()) if isinstance(thread, str) else ()
    if not conversation.get("channel_conversation_id"):
        return ()
    return owner, "", (str(conversation.get("channel") or "chat"), str(conversation["channel_conversation_id"]),
                       str(conversation.get("channel_user_id") or "local-cli"))


def _processing_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# 函数用途: 取处理中请求这一刻的版本指纹；不是普通文件时返回 None，已离开处理中时抛 FileNotFoundError。
def _observed_processing_stamp(path: Path) -> tuple | None:
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        return _kept_processing_stamp(kept_files.stat_file(path))
    current = path.lstat()
    return _processing_stamp(current) if stat.S_ISREG(current.st_mode) else None


def _kept_processing_stamp(info) -> tuple:
    return 0, 0, info.st_size, info.st_mtime_ns, info.revision


def _read_processing_lane(path: Path, stamp: tuple) -> tuple[tuple | None, tuple]:
    from .io import read_json_file_report, read_json_snapshot

    for step in (0, 1):
        report = read_json_file_report(path, context="gateway.s11.admitted_request", blocking=False)
        if report.lock_busy:
            # processing 写者原子发布。只读提示不等文件锁，后续持久领取仍须独立核验。
            report = read_json_snapshot(path, context="gateway.s11.admitted_request", trusted_root=path.parent)
        observed = _observed_processing_stamp(path)
        if observed is None:
            return None, ()
        if observed == stamp:
            lane = () if report.load_error or not report.payload else _admitted_lane(report.payload, path.stem)
            return stamp, lane
        # DirEntry 会记住第一次 stat；普通更新改用刚核实的版本重读，不复用旧提示。
        if step == 0:
            stamp = observed
    # 连续更新时仅取一次当前原子快照作让行提示，不把它绑定到未经核实的版本。
    report = read_json_snapshot(path, context="gateway.s11.admitted_request", trusted_root=path.parent)
    return None, (() if report.load_error or not report.payload else _admitted_lane(report.payload, path.stem))


def _store_admitted_lanes(items) -> None:
    if not items:
        return
    with _HISTORY_REPAIR_LOCK:
        for path, stamp, lane in items:
            _ADMITTED_LANES[path] = stamp, lane
            _ADMITTED_LANES.move_to_end(path)
        while len(_ADMITTED_LANES) > _HISTORY_REPAIR_LIMIT:
            _ADMITTED_LANES.popitem(last=False)


def _processing_lane(entry):
    path = Path(entry.path)
    info = entry.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        return ()
    stamp = _processing_stamp(info)
    with _HISTORY_REPAIR_LOCK:
        cached = _ADMITTED_LANES.get(path)
        if cached is not None and cached[0] == stamp:
            _ADMITTED_LANES.move_to_end(path)
            return cached[1]
    verified_stamp, lane = _read_processing_lane(path, stamp)
    if verified_stamp is not None:
        _store_admitted_lanes(((path, verified_stamp, lane),))
    return lane


def _indexed_owner_processing_names(paths, identity) -> tuple[str, ...] | None:
    from . import request_active_index as active_index
    from .paths import GatewayPaths

    if not isinstance(paths, GatewayPaths):
        return None
    shards = (active_index.owner_active_shard(identity),)
    view = active_index.read_active_shards(paths.inbox, shards, limit=None, include_pending=True)
    if view.gap in active_index.ACTIVE_INDEX_ASSISTABLE_GAPS:
        if view.gap == "STATUS_ACTIVE_INDEX_MISSING" and active_index.active_spool_is_known_empty(paths.inbox):
            return ()
        try:
            active_index.reconcile_active_slice(paths.inbox)
        except active_index.ACTIVE_INDEX_READ_FAILURES:
            active_index.wake_active_index_after_failure(paths.inbox)
            return None
        view = active_index.read_active_shards(paths.inbox, shards, limit=None, include_pending=True)
    if view.gap:
        active_index.wake_active_index_after_failure(paths.inbox)
        return None
    return view.names


def _stat_candidate_file(path: Path) -> os.stat_result | None:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:  # absent: active_members also holds pending turns and finished turns before forget
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _stat_scandir_entry(entry) -> os.stat_result | None:
    try:
        info = entry.stat(follow_symlinks=False)
    except FileNotFoundError:  # absent: processing request left directory between readdir and stat
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _read_processing_lane_if_present(path: Path, stamp: tuple) -> tuple[tuple | None, tuple]:
    try:
        return _read_processing_lane(path, stamp)
    except FileNotFoundError:  # absent: processing request left directory while reading snapshot
        return None, ()


def _observe_processing_candidates(paths, names: tuple[str, ...] | None) -> list[tuple[Path, tuple]]:
    from ..user_space import kept_files

    observed: list[tuple[Path, tuple]] = []
    if kept_files.active_dir(paths.processing) is not None:
        if names is not None:
            for name in names:
                path = paths.processing / name
                try:
                    info = kept_files.stat(path)
                except FileNotFoundError:  # absent: active_members also holds pending turns and finished turns before forget
                    continue
                observed.append((path, _kept_processing_stamp(info)))
            return observed
        for name, mtime_ns, rev, size in kept_files.list_stats(paths.processing, "*.json"):
            observed.append((paths.processing / name, (0, 0, size, mtime_ns, rev)))
        return observed
    if names is not None:
        for name in names:
            path = paths.processing / name
            info = _stat_candidate_file(path)
            if info is not None:
                observed.append((path, _processing_stamp(info)))
        return observed
    try:
        scandir = os.scandir(paths.processing)
    except FileNotFoundError:  # absent: processing spool directory has not been created yet
        return observed
    with scandir as entries:
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            info = _stat_scandir_entry(entry)
            if info is not None:
                observed.append((Path(entry.path), _processing_stamp(info)))
    return observed


def _partition_cached_lanes(observed: list[tuple[Path, tuple]]) -> tuple[list[tuple], list[tuple[Path, tuple]]]:
    lanes: list[tuple] = []
    misses: list[tuple[Path, tuple]] = []
    with _HISTORY_REPAIR_LOCK:
        for path, stamp in observed:
            cached = _ADMITTED_LANES.get(path)
            if cached is not None and cached[0] == stamp:
                _ADMITTED_LANES.move_to_end(path)
                if cached[1]:
                    lanes.append(cached[1])
            else:
                misses.append((path, stamp))
    return lanes, misses


def _collect_owner_lanes(paths, identity) -> tuple[tuple, ...]:
    observed = _observe_processing_candidates(paths, _indexed_owner_processing_names(paths, identity))
    if not observed:
        return ()
    lanes, misses = _partition_cached_lanes(observed)
    verified: list[tuple[Path, tuple, tuple]] = []
    for path, stamp in misses:
        verified_stamp, lane = _read_processing_lane_if_present(path, stamp)
        if verified_stamp is not None:
            verified.append((path, verified_stamp, lane))
        if lane:
            lanes.append(lane)
    _store_admitted_lanes(verified)
    return tuple(lane for lane in lanes if lane and lane[0] == identity)


def admitted_user_input_on_lane(
    agent: object,
    thread_id: str,
    *,
    lane_view: dict | None = None,
) -> bool:
    """只读取当前准入请求，按宿主冻结的 owner 和会话归属确认用户回合。"""
    from .paths import gateway_paths

    if not getattr(getattr(agent, "config", None), "gateway_workspace", None):
        return False
    home = getattr(agent, "home_paths", None)
    identity = getattr(home, "identity", None)
    if identity is None:
        # SimpleAgent 的 home_paths 持有完整路径编号，冻结请求使用短编号。
        from ..user_space.owner_resolver import owner_identity_from_owner_id

        try:
            identity = owner_identity_from_owner_id(getattr(home, "owner_id", ""))
        except ValueError:
            return False
    paths = gateway_paths(agent)

    def lane_matches(lane):
        if not lane or lane[0] != identity:
            return False
        _, thread, route = lane
        if thread:
            return thread == thread_id
        store = getattr(agent, "conversation_store", None)
        if store is None:
            return False
        selected, error = store.threads.resolve_report(
            channel=route[0], channel_conversation_id=route[1], channel_user_id=route[2],
        )
        return selected is not None and not error and selected.thread_id == thread_id

    if lane_view is not None:
        view_key = (paths.processing, identity)
        owner_lanes = lane_view.get(view_key)
        if owner_lanes is None:
            owner_lanes = _collect_owner_lanes(paths, identity)
            lane_view[view_key] = owner_lanes
        return any(lane_matches(lane) for lane in owner_lanes)

    observed = _observe_processing_candidates(paths, _indexed_owner_processing_names(paths, identity))
    if not observed:
        return False
    lanes, misses = _partition_cached_lanes(observed)
    if any(lane_matches(lane) for lane in lanes):
        return True
    if not misses:
        return False
    verified: list[tuple[Path, tuple, tuple]] = []
    matched = False
    for path, stamp in misses:
        verified_stamp, lane = _read_processing_lane_if_present(path, stamp)
        if verified_stamp is not None:
            verified.append((path, verified_stamp, lane))
        if lane_matches(lane):
            matched = True
            break
    _store_admitted_lanes(verified)
    return matched


# LLM: 这里只表示准确请求、目标或活动任务选出的合格工作区，不证明当前回合已执行任务；生命周期仍在首个可升级工具调用时激活。
# 类用途: 保存本轮具有结构化执行权的确切任务目录，普通历史投影不会自动进入这里。
@dataclass(frozen=True)
class GatewayWorkspaceSelection:
    task_id: str
    status: str
    goal: str
    task_path: str
    execution_running: bool = False
    execution_state_available: bool = True
    execution_sources: tuple[str, ...] = ()


# LLM: 投影一个owner/thread与原授权目录；compact_context冻结本次实际摘要范围，source只给内部恢复保留原未窗口化来源。
# 类用途: 保存本轮会话、工作目录与可选只读压缩来源，展示历史不能取代原文来源。
@dataclass(frozen=True)
class GatewayConversationContext:
    history_repair_progress: dict[str, object] = field(default_factory=dict, kw_only=True, repr=False)
    history_revision: tuple | None = field(default=None, kw_only=True, repr=False)
    thread_id: str = ""
    cwd: str = ""
    runtime_workspace_roots: tuple[str, ...] = ()
    # LLM: 入口冻结的有效学习来源（线程记录与排除名单合成）；None 表示宿主不能证明来源，按不可学处理。
    # 字段用途: 供回合参数与子代理 spawn 继承同一来源事实，来源缺失时保持不写（fail-closed）。
    learning_source: dict[str, object] | None = None
    compact_summary: str = ""
    compact_operation_evidence: dict[str, object] = field(default_factory=dict)
    compact_operation_evidence_ref: str = ""
    # LLM: 保留尾部的操作事实必须独立于正文，防止纯文本历史投影丢失最近已验证的副作用。
    # 字段用途: 保存近期未压缩 assistant metadata 中的程序核验事实，与摘要证据分栏注入下一轮。
    recent_operation_evidence: dict[str, object] = field(default_factory=dict)
    compact_generation: int = 0
    verbose_level: str = "off"
    scope: ConversationScope | None = None
    # LLM: 已裁决的完整历史只以只读来源保存（同次冻结地址加原单行规则），只在原 native/text 准备边界解析；
    # Gateway 上下文不再同时持有具体副本，避免准备阶段两份完整正文。
    # 字段用途: 供会话种子和转录注入按原规则重放本轮历史。
    history_source: ConversationHistorySource | None = field(default=None, repr=False)
    # LLM: 冻结历史来源的同一遍选择里记下的上一条用户消息预览及身份，只给本轮召回做第二路词面查询，不是历史权威。
    # 字段用途: 透传给会话种子的 previous_user_turn；群 owner、首轮或没有合格用户行时为 None。
    previous_user_turn: PreviousUserTurn | None = field(default=None, repr=False, compare=False)
    recent_artifacts: tuple[dict[str, object], ...] = ()
    workspace_task: GatewayWorkspaceSelection | None = None
    # LLM: 这些准确所有者及线程的已完成任务引用仅供模型发现，不选择cwd、不授予写权限，也不绕过准确路径的运行时重绑定。
    # 字段用途: 保存同一会话最近完成任务的精确目录候选，让模型能识别“回到上个项目”而不靠猜路径。
    recent_task_workspaces: tuple[dict[str, str], ...] = ()
    # LLM: 这些是观察账本中有界且准确匹配根任务的子代理终态交付；提示渲染须与聊天正文分开，并省略执行器私有载荷。
    # 字段用途: 保存当前根任务直属子代理的完成回复和精确产物引用，供普通后续轮直接整合。
    subagent_completions: dict[str, object] = field(default_factory=dict)
    thread_goal: dict[str, object] | None = None
    named_work: tuple[dict[str, str], ...] = ()
    load_errors: tuple[dict, ...] = ()
    compact_context: AppliedCompactContext | None = field(default=None, repr=False)
    compact_source: ConversationCompactSource | None = field(default=None, repr=False)
    load_warnings: tuple[dict, ...] = ()
    prep_steps_ms: dict[str, float] = field(default_factory=dict, kw_only=True, repr=False)
    # LLM: IC-R3-TIMELINE-STEPS（R3-3 经 getattr 读取，字段名不得改）：顶层步骤与 prep_steps_ms 同值，另含 compact_load 的
    #   三个子段 compact_read_file / compact_parse / compact_index_query（毫秒，三者之和约等于 compact_load，不与顶层相加）。
    # 字段用途: 本轮上下文准备的分步耗时（含 Compact 加载三段拆分），供请求时间线与慢准备日志使用。
    context_prep_steps_ms: dict[str, float] = field(default_factory=dict, kw_only=True, repr=False)
    # 字段用途: 本轮 Compact 加载是否复用了进程内增量缓存（完全命中或仅解析新增尾部）；回填或未走缓存为 False。
    compact_cache_hit: bool = field(default=False, kw_only=True)
    # LLM: 60TUI-2.5：由 load_warnings 中会降低上下文完整性的项投影成结构化原因（来源、错误码、错误类型、覆盖），
    #   不含正文；仅覆盖说明类告警（task_context_window）不算降级。调用方与日志据此区分降级上下文与完整上下文。
    # 字段用途: 本轮上下文部分覆盖的结构化原因；空元组即完整覆盖。
    partial_reasons: tuple[dict[str, str], ...] = field(default=(), kw_only=True)

    # LLM: 只由 partial_reasons 推出，不另存第二份事实。
    # 函数用途: 返回本轮上下文覆盖级别：complete 或 partial。
    @property
    def coverage(self) -> str:
        return "partial" if self.partial_reasons else "complete"


class _GatewayLoadErrors(list):
    """本次加载的错误与非阻断警告共用生命周期，不给历史索引修复授予写权。"""

    def __init__(self):
        super().__init__()
        self.warnings: list[dict] = []
        self.task_link_reports: dict[tuple[str, tuple[str, ...]], tuple[list, list]] = {}


# LLM: 只给带分级通道的请求降级；旧的普通列表调用方仍收到原错误，不修复任何持久索引。
# 函数用途: 把辅助上下文读取失败登记为同次告警，保留普通列表语义。
def _degrade(load_errors: list[dict], error: dict) -> None:
    if isinstance(load_errors, _GatewayLoadErrors):
        load_errors.warnings.append(error)
    else:
        load_errors.append(error)


def _gateway_task_links(store, thread_id, load_errors, *, required_task_ids=()):
    """常规请求只读近期窗口、活动集与准确引用，不随终态历史增长而全扫。"""
    required = tuple(required_task_ids)
    if isinstance(load_errors, _GatewayLoadErrors):
        key = (thread_id, required)
        cached = load_errors.task_link_reports.get(key)
        if cached is not None:
            return list(cached[0]), list(cached[1])
        # 同一轮加载内，若所需任务已包含在已读基础窗口中，直接复用已缓存窗口，避免重复全窗口扫描。
        base = load_errors.task_link_reports.get((thread_id, ()))
        if base is not None:
            base_links, base_errors = base
            base_ids = {tid for link in base_links if (tid := getattr(link, "task_id", ""))}
            if required and all(task_id in base_ids for task_id in required):
                load_errors.task_link_reports[key] = (list(base_links), list(base_errors))
                return list(base_links), list(base_errors)
        elif not required:
            for (cached_thread_id, _), (cached_links, cached_errors) in load_errors.task_link_reports.items():
                if cached_thread_id == thread_id and not cached_errors:
                    load_errors.task_link_reports[key] = (list(cached_links), list(cached_errors))
                    return list(cached_links), list(cached_errors)
    links, errors, warnings, coverage = store.tasks.context_report(
        thread_id, required_task_ids=required,
    )
    if isinstance(load_errors, _GatewayLoadErrors):
        for warning in warnings:
            if warning not in load_errors.warnings:
                load_errors.warnings.append(warning)
        if coverage.get('recent_from', 0) > 0:
            warning = {'code': 'task_context_window', 'coverage': coverage}
            if warning not in load_errors.warnings:
                load_errors.warnings.append(warning)
        load_errors.task_link_reports[key] = (list(links), list(errors))
        remember_record(request_history.gateway_identifier_redactions, (store, thread_id, required), tuple(links))
        return list(links), list(errors)
    return links, errors


# LLM: 模型面/钩子/defer只由内部宿主构造，不从请求JSON读取；defer不是force=False，而是明确不执行摘要和CAS。
# 类用途: 保存会话加载要求；恢复轮可先只读加载来源，等待完整请求准备后再压缩。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class GatewayConversationLoadRequest:
    agent: SimpleAgent
    request: dict
    request_id: str
    prompt: str
    on_chunk: object | None = None
    loaded_tool_names: tuple[str, ...] = ()
    model_surface: ConversationCompactModelSurface | None = None
    on_thread_loaded: Callable[[object], None] | None = None
    defer_compact: bool = False
    allow_history_defer: bool = field(default=False, kw_only=True)
    # 马上去拿会话车道的调用方：拿到就随用户消息登记这次发言，要等才先登记。
    defer_activity: bool = field(default=False, kw_only=True)


# LLM: 压缩开始先按捕获代次CAS把数值遥测存入准确线程，再发布事件；该数据只用于展示，不是历史、计费或压缩权威。
# 函数用途: 压缩开始先保存同一会话的新容量再通知界面，避免后台刷新恢复旧模型数字；遥测失败不打断压缩。
def _gateway_compact_progress_callback(
    on_chunk: object,
    *,
    store: object | None = None,
    thread: object | None = None,
) -> Callable[[dict[str, object]], object] | None:
    writer = getattr(on_chunk, "write_conversation_compact_progress", None)
    if not callable(writer):
        return None

    # LLM: 同代次的数值写入先于公开事件；遥测失败不改变原压缩回调或结果，也不增加模型调用。
    # 函数用途: 先落当前线程的显示快照，再送出进度，原聊天历史与成本账本不变。
    def publish(payload: dict[str, object]) -> object:
        from ..conversation.context_usage import public_context_usage_identity

        identity = getattr(on_chunk, "context_usage_identity", {})
        identity = identity if isinstance(identity, dict) else {}
        thread_id = str(getattr(thread, "thread_id", "") or "")
        identity = {**identity, **public_context_usage_identity({"thread_id": thread_id})}
        payload = {**payload, **identity}
        usage_writer = getattr(on_chunk, "write_context_usage", None)
        if payload.get("phase") == "started" and payload.get("context_window_tokens") and callable(usage_writer):
            usage = {
                "schema": CONTEXT_USAGE_SCHEMA,
                "estimated": True,
                "protocol": "unknown",
                "context_window_tokens": payload["context_window_tokens"],
                "compact_trigger_tokens": payload.get("trigger_tokens", 0),
                "current_tokens": payload.get("before_tokens", 0),
                **identity,
            }
            from ..conversation.context_usage import save_context_usage_snapshot

            save_context_usage_snapshot(store, thread, usage)
            usage_writer(usage)
        return writer(payload)

    return publish


# LLM: 此预检查只解析耐久 thread，领取执行车道后必须重新加载上下文，不能复用过期历史。
# 函数用途: 在选模型和等候车道之前确认线程身份及目录，报告原始持久化问题。
def preflight_gateway_conversation(
    inputs: GatewayConversationLoadRequest,
) -> GatewayConversationContext:
    """Resolve only the durable thread identity before reserving its run lane."""
    spec = inputs.request.get("conversation")
    if not isinstance(spec, dict):
        return GatewayConversationContext()
    store = getattr(inputs.agent, "conversation_store", None)
    if store is None:
        return GatewayConversationContext(
            load_errors=({"error_code": "conversation_store_unavailable"},)
        )
    thread, error = _load_gateway_thread(inputs, store, spec)
    if error is not None or thread is None:
        return GatewayConversationContext(
            load_errors=(error or {"error_code": "thread_unavailable"},)
        )
    _bind_gateway_stream_identity(inputs, thread)
    return GatewayConversationContext(
        thread_id=str(thread.thread_id or ""),
        cwd=str(getattr(thread, "cwd", "") or ""),
        runtime_workspace_roots=tuple(
            str(item)
            for item in (getattr(thread, "runtime_workspace_roots", ()) or ())
            if str(item or "").strip()
        ),
        learning_source=_gateway_effective_learning_source(inputs.agent, thread),
        compact_generation=max(0, int(getattr(thread, "compact_generation", 0) or 0)),
    )


class HistoryReadPurpose(Enum):
    STATUS = "status"
    PRE_EXECUTION = "pre_execution"


def ledger_identity_failed(cause):
    return cause in {"GATEWAY_HISTORY_LEDGER_REPLACED", "GATEWAY_HISTORY_LEDGER_UNSAFE"}


def _repair_gateway_history(store, thread_id, load_errors, *, revision, purpose: HistoryReadPurpose):
    verified, cause = _verified_history_progress(store, thread_id, revision=revision, purpose=purpose)
    foreground = purpose is HistoryReadPurpose.PRE_EXECUTION
    if verified is not None:
        if not verified["index_ready"]:
            _schedule_history_repair(store, thread_id, foreground=foreground)
        return verified
    key = (str(getattr(getattr(store, "storage", None), "root", "")), str(thread_id))
    with _HISTORY_REPAIR_LOCK:
        failed = _HISTORY_REPAIR_FAILURES.get(key)
    enqueued = not failed and not ledger_identity_failed(cause) and _schedule_history_repair(
        store, thread_id, foreground=foreground,
    )
    projected_cause = "history_state_unreadable" if cause == "GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING" else cause
    _degrade(load_errors, {
        "code": "history_repair_pending", "context": "gateway.conversation.history_repair",
        "coverage": "partial", "reason": cause,
    })
    return {"repair_thread_id": thread_id, "repairs_remaining": True,
            "verified_read_only": False, "history_repair_cause": projected_cause,
            "required_revision": json.loads(json.dumps(revision)) if revision is not None else None,
            "covered_revision": None, "history_repair_enqueued": enqueued,
            "error_code": failed[0] if failed else cause}


def _verified_history_progress(store, thread_id, *, revision=None,
                               purpose: HistoryReadPurpose = HistoryReadPurpose.STATUS):
    root = getattr(getattr(store, "storage", None), "root", None)
    if root is None or not thread_id:
        return None, "history_state_unreadable"
    repair_dir = Path(root) / "message_repairs"
    try:
        stamp = request_history._legacy_source_stamp(repair_dir)
        with _HISTORY_REPAIR_LOCK:
            verified_stamp = _HISTORY_LEGACY_VERIFIED.get(str(root))
        if stamp is not None and stamp != verified_stamp:
            legacy = _legacy_repairs_present(repair_dir)
            if legacy is not False:
                return None, "legacy_scan_unverified" if legacy is None else "legacy_repairs_pending"
        raw_path = store.storage.message_path(thread_id)
        known_clean = (
            revision is not None
            and isinstance(revision, tuple)
            and len(revision) == 2
            and revision[1] is not None
            and transcript_generation.is_known_clean_head(revision[1][:5])
        )
        if not known_clean:
            try:
                with raw_path.open("rb") as hot:
                    if hot.seek(0, os.SEEK_END) and hot.seek(-1, os.SEEK_END) >= 0 and hot.read(1) != b"\n":
                        return None, "transcript_tail_unsealed"
            except FileNotFoundError:  # absent: transcript file not created yet
                pass
        ledger = GatewayHistoryLedger(store)
        pending, coverage, covered_revision = (
            ledger.read_thread_state(thread_id, include_revision=True)
            if ledger.uses_runtime_db
            else _ledger_read_state(ledger.path, thread_id, include_revision=True)
        )
        if pending:
            return None, "queued_repairs_pending"
        if request_history._legacy_source_stamp(repair_dir) != stamp:
            return None, "legacy_source_changed"
        revision = store.messages.history_revision(thread_id) if revision is None else revision
        manifest, hot = revision
        required = json.dumps(revision)
        index_ready = (
            (not manifest and not hot)
            or (hot is not None and coverage is not None and covered_revision == required
                and coverage[2] == json.dumps(hot[2:5]))
        )
        if store.messages.history_revision(thread_id, once_per_step=True) != revision:
            return None, "canonical_history_changed"
    except (OSError, sqlite3.Error, DataCorruptionError) as exc:
        if (purpose is HistoryReadPurpose.PRE_EXECUTION and isinstance(exc, RuntimeDatabaseDeferred)
                and getattr(exc, "effect_scope", None) == "projection_read"
                and getattr(exc, "retryable", False)):
            raise
        return None, request_history.history_repair_error_code(exc)
    return {"repair_thread_id": thread_id, "legacy_complete": True, "legacy_source_stamp": stamp,
            "repairs_remaining": False, "index_ready": index_ready, "repair_error": False,
            "required_revision": json.loads(required),
            "covered_revision": json.loads(required) if index_ready else None,
            "verified_read_only": True}, ""


def _legacy_repairs_present(repair_dir: Path) -> bool | None:
    deadline = time.monotonic() + _LEDGER_READ_TIMEOUT_SECONDS
    with os.scandir(repair_dir) as entries:
        for index, entry in enumerate(entries):
            if index >= _HISTORY_REPAIR_ENTRIES or time.monotonic() >= deadline:
                return None
            if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                return True
    return False


def _ledger_member(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError("GATEWAY_HISTORY_LEDGER_UNSAFE: expected regular single-link SQLite files")
    return info


def _same_ledger(path, before):
    current = _ledger_member(path)
    if current is None or not os.path.samestat(before, current):
        raise DataCorruptionError("GATEWAY_HISTORY_LEDGER_REPLACED: original SQLite file changed")
    return current


def _ledger_read_state(path: Path, thread_id: str, *, include_revision=False, retry=True):
    scope_info = resolve_gateway_history_owner_scope(path.parent)
    if scope_info is not None:
        from ..user_space import kept_files

        if kept_files.is_writable_process() or is_owner_gateway_history_marked(scope_info[0]):
            return read_runtime_gateway_history_state(
                scope_info[0], scope_info[1], thread_id, include_revision=include_revision,
            )
    # 前台在同一个短预算内最多再读两次；后台由原有的修复队列退避，不在维护片里循环。
    deadline = time.monotonic() + _LEDGER_READ_TIMEOUT_SECONDS
    before = _ledger_member(path)
    if before is None:
        return (False, None, None) if include_revision else (False, None)
    retries = 2 if retry else 0
    while True:
        try:
            return _ledger_snapshot(path, thread_id, before, include_revision, deadline)
        except HistoryLedgerChanged:
            # 上一次只读连接已关闭。续读可以换侧文件，但不能顺手接受换过的主库。
            before = _same_ledger(path, before)
            if not retries or time.monotonic() >= deadline:
                raise
            retries -= 1


def _ledger_snapshot(path, thread_id, before, include_revision, deadline):
    wal, shm = (Path(str(path) + extension) for extension in ("-wal", "-shm"))
    wal_before, shm_before = _ledger_member(wal), _ledger_member(shm)
    if wal_before and not shm_before:
        raise HistoryLedgerChanged("history WAL is waiting for its shared-memory file")
    uri = path.absolute().as_uri() + ("?mode=ro" if wal_before else "?mode=ro&immutable=1")
    from ..io.sqlite_pool import open_budgeted_sqlite

    try:
        remaining = max(0.0, deadline - time.monotonic())
        connection = open_budgeted_sqlite(path, uri, uri=True, timeout=remaining,
                                          factory=sqlite_connection_factory())
    except RuntimeDatabaseDeferred as exc:
        # 此处只登记只读连接。不能给 BEGIN 后的 SQL 错误补签未开始。
        if (getattr(exc, "effect_scope", None) == "database_connection_admission"
                or exc.reason == "sqlite_connection_capacity"):
            exc.effect_scope = "projection_read"
            exc.effect_outcome = "not_started"
            exc.retryable = getattr(exc, "retryable", True)
        raise
    with closing(connection) as conn:
        conn.execute("BEGIN")
        schema = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name IN ('repairs','coverage','coverage_revision','facts')")}
        required_tables = {"repairs", "coverage", "facts"} if include_revision else {"repairs", "coverage"}
        if not required_tables <= schema:
            raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair")
        pending = conn.execute("SELECT 1 FROM repairs WHERE thread=? LIMIT 1", (thread_id,)).fetchone()
        coverage = conn.execute("SELECT identity,cursor,stamp FROM coverage WHERE thread=?", (thread_id,)).fetchone()
        covered = (GatewayHistoryLedger.covered_revision(conn, thread_id, coverage)
                   if include_revision and "coverage_revision" in schema else None)
        after = _same_ledger(path, before)
        wal_after, shm_after = _ledger_member(wal), _ledger_member(shm)
        if wal_before:
            for old, new in ((wal_before, wal_after), (shm_before, shm_after)):
                if new is None:
                    raise HistoryLedgerChanged("history WAL closed during verification")
                if not os.path.samestat(old, new):
                    raise HistoryLedgerChanged("history WAL/SHM reopened during verification")
        elif wal_after or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            # immutable 快照不能包含同一安全 inode 后来发表的工作；重新读 WAL 或主库。
            raise HistoryLedgerChanged("history version changed during immutable verification")
    return (pending is not None, coverage, covered) if include_revision else (pending is not None, coverage)


def register_history_repair_waker(callback):
    with _HISTORY_REPAIR_LOCK:
        _HISTORY_REPAIR_WAKE.add(callback)

    def unregister():
        with _HISTORY_REPAIR_LOCK:
            _HISTORY_REPAIR_WAKE.discard(callback)

    return unregister


def _notify_history_repairs():
    with _HISTORY_REPAIR_LOCK:
        callbacks = tuple(_HISTORY_REPAIR_WAKE)
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.warning("GATEWAY_HISTORY_REPAIR_NOTIFY_FAILED", exc_info=True)


def _schedule_history_repair(store, thread_id, *, foreground=False):
    root = getattr(getattr(store, "storage", None), "root", None)
    if root is None or not thread_id:
        return False
    key = (str(root), str(thread_id))
    with _HISTORY_REPAIR_LOCK:
        queue = _indexed_history_queue()
        if key in queue:
            if foreground:
                queue.prioritize(key)
            return True
        if key in _HISTORY_REPAIR_FAILURES or len(queue) >= _HISTORY_REPAIR_LIMIT:
            return False
        queue[key] = (store, 0, 0.0, "")
        if foreground:
            queue.prioritize(key)
    _notify_history_repairs()
    return True


def history_repair_status(store, thread_id, *, required_revision=None):
    """查询调度事实及原线程的已提交覆盖证明。旧代次不能冒充已覆盖。"""
    required = json.loads(json.dumps(required_revision)) if required_revision is not None else None
    result = dict(status="unknown", thread_id=thread_id, required_revision=required,
                  covered_revision=None, error_code="")
    key = (str(getattr(getattr(store, "storage", None), "root", "")), str(thread_id))
    with _HISTORY_REPAIR_LOCK:
        if key in _HISTORY_REPAIR_RUNNING:
            return dict(result, status="running")
        job = _HISTORY_REPAIR_QUEUE.get(key)
        if job is not None:
            return dict(result, status="backoff" if job[2] > time.monotonic() else "queued", error_code=job[3])
        failed = _HISTORY_REPAIR_FAILURES.get(key)
    if failed is not None and _history_repair_generation(store) != failed[1]:
        with _HISTORY_REPAIR_LOCK:
            if _HISTORY_REPAIR_FAILURES.get(key) == failed:
                _HISTORY_REPAIR_FAILURES.pop(key, None)
            failed = _HISTORY_REPAIR_FAILURES.get(key)
    report, cause = _verified_history_progress(store, thread_id)
    if report is None or not report["index_ready"]:
        if ledger_identity_failed(cause):
            return dict(result, status="failed", error_code=cause)
        if failed is not None:
            return dict(result, status="failed", error_code=failed[0])
        return dict(result, error_code=cause or "GATEWAY_HISTORY_INDEX_PENDING")
    if failed is not None:
        with _HISTORY_REPAIR_LOCK:
            if _HISTORY_REPAIR_FAILURES.get(key) == failed:
                _HISTORY_REPAIR_FAILURES.pop(key, None)
    if required is not None and required != report["covered_revision"]:
        return dict(result, covered_revision=report["covered_revision"], error_code="canonical_history_changed")
    return dict(result, status="ready", required_revision=report["covered_revision"],
                covered_revision=report["covered_revision"], index_ready=True)


def _history_repair_generation(store):
    """文件替换后旧发布失败不再占用本线程；同库其它线程写入不会重置。"""
    ledger = GatewayHistoryLedger(store)
    if ledger.uses_runtime_db:
        return ledger.generation_identity()
    identities = []
    for path in (ledger.path.parent, ledger.path):
        try:
            info = path.lstat()
        except OSError:
            identities.append(None)
        else:
            identities.append((info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)))
    return tuple(identities)


def _waiting_history_state(store, thread_id, required_revision, *, pending_path=None):
    state = history_repair_status(store, thread_id, required_revision=required_revision)
    if state["error_code"] == "canonical_history_changed" and state["covered_revision"] is not None:
        # 修复自己可能追加原延迟正文。等待证据保留旧修订 CAS，资格使用已证明覆盖的新修订。
        return dict(state, status="ready", error_code="", index_ready=True,
                    required_revision=state["covered_revision"])
    if state["status"] == "unknown" and _schedule_history_repair(store, thread_id, foreground=True):
        state = dict(state, status="queued")
    if state["status"] in {"queued", "running", "backoff"}:
        key = (str(store.storage.root), str(thread_id))
        with _HISTORY_REPAIR_LOCK:
            queue = _indexed_history_queue()
            if key in queue or key in _HISTORY_REPAIR_RUNNING:
                queue.prioritize(key, pending_path)
            else:
                # 修复在上面的状态读取与登记之间结束，不能丢掉这次唤醒。
                queue.signal(pending_path)
    return state


def register_waiting_history_repair(store, thread_id, *, required_revision=None, pending_path=None):
    """已耐久 park 后登记原线程修复；处理完成先于 waiter 发表的窗口。"""
    result = _waiting_history_state(store, thread_id, required_revision, pending_path=pending_path)
    if result["status"] in {"ready", "failed"}:
        with _HISTORY_REPAIR_LOCK:
            _indexed_history_queue().signal(pending_path)
    _notify_history_repairs()
    return result


def take_history_wait_signal(inbox):
    """只给原网关交付重查路径，不携带准入证明或历史正文。"""
    with _HISTORY_REPAIR_LOCK:
        return _indexed_history_queue().take_signal(inbox)


def history_wait_signals_pending(inbox, *, retry=()):
    """只给瞬时冲突再排一个快片，不在同一片反复读取；持久等待区负责后续恢复。"""
    with _HISTORY_REPAIR_LOCK:
        queue = _indexed_history_queue()
        for path in retry:
            queue.signal(path, retried=True)
        return queue.signals_pending(inbox)


def waiting_history_preparation_proof(paths, pending_payload, *, agent, pending_path=None):
    """沿冻结 owner 只读定位原库并核实耐久覆盖，缺投影时重登记维护。"""
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from .owner_conversation_store import owner_conversation_store
    from .paths import gateway_paths
    from .request_owner_binding import frozen_request_owner

    episode = pending_payload.get("history_preparation_episode")
    claim = pending_payload.get("conversation_claim")
    request_id = pending_payload.get("id")
    if (pending_payload.get("status") != "pending"
            or not isinstance(episode, dict) or episode.get("status") != "waiting"
            or episode.get("schema_version") != "gateway_history_preparation_episode.v1"
            or not isinstance(request_id, str) or not request_id or episode.get("request_id") != request_id
            or not isinstance(episode.get("episode_id"), str) or not episode["episode_id"]
            or type(episode.get("wait_generation")) is not int or episode["wait_generation"] <= 0):
        return {"status": "unknown", "error_code": "GATEWAY_HISTORY_WAIT_BINDING_INVALID"}
    thread_id = episode.get("thread_id")
    if (not isinstance(thread_id, str) or not thread_id or (claim is not None and (
            not isinstance(claim, dict) or claim.get("schema_version") != "gateway_conversation_claim.v1"
            or claim.get("request_id") != request_id or claim.get("thread_id") != thread_id))):
        return {"status": "unknown", "error_code": "GATEWAY_HISTORY_WAIT_THREAD_INVALID"}
    required = episode.get("required_revision")
    wait = {"thread_id": thread_id, "waiting_required_revision": required,
            "wait_generation": episode["wait_generation"], "episode_id": episode["episode_id"]}
    try:
        owner = frozen_request_owner(pending_payload)
        if agent is None or owner is None:
            return dict(wait, status="unknown", error_code="GATEWAY_HISTORY_WAIT_OWNER_UNAVAILABLE")
        if gateway_paths(agent).root != paths.root:
            return dict(wait, status="unknown", error_code="GATEWAY_HISTORY_WAIT_GATEWAY_MISMATCH")
        home = resolve_owner_home(agent.home_paths.root, owner)
        store = owner_conversation_store(agent, home_paths_with_owner(agent.home_paths, home), initialize=False)
        wait["owner_id"] = home.owner_id
        root = Path(store.storage.root)
        namespace = _waiting_history_namespace(root)
        result = _waiting_history_state(store, thread_id, required, pending_path=pending_path)
        if _waiting_history_namespace(root) != namespace:
            return dict(wait, status="unknown", error_code="GATEWAY_HISTORY_WAIT_NAMESPACE_CHANGED")
    except HistoryNamespaceUnsafe as exc:
        return dict(wait, status="failed", error_code=exc.error_code)
    except (OSError, ValueError, DataCorruptionError) as exc:
        return dict(wait, status="unknown", error_code=request_history.history_repair_error_code(exc))
    result.update(wait, namespace_revision=namespace)
    if result["status"] == "ready":
        result["coverage_watermark"] = sha256(json.dumps(
            [namespace, result["covered_revision"]], separators=(",", ":")).encode()).hexdigest()
    return result


class HistoryNamespaceUnsafe(DataCorruptionError):
    error_code = "GATEWAY_HISTORY_WAIT_NAMESPACE_UNSAFE"


def _waiting_history_namespace(root):
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise HistoryNamespaceUnsafe("expected original owner conversation directory")
    return [info.st_dev, info.st_ino]


def _indexed_history_queue():
    global _HISTORY_REPAIR_QUEUE
    # 旧内存队列整体替换时，在原锁内一次接管，随后只按键维护。
    if not isinstance(_HISTORY_REPAIR_QUEUE, _HistoryRepairQueue):
        indexed = _HistoryRepairQueue()
        indexed.update(_HISTORY_REPAIR_QUEUE)
        _HISTORY_REPAIR_QUEUE = indexed
    return _HISTORY_REPAIR_QUEUE


def _free_history_slots() -> int:
    return _HISTORY_REPAIR_PARALLELISM - len(_HISTORY_REPAIR_RUNNING) - int(wal_checkpoint_active())


def gateway_history_repairs_due() -> bool:
    due = gateway_history_repair_due_seconds()
    return due is not None and due <= 0.0


def gateway_history_repair_due_seconds() -> float | None:
    with _HISTORY_REPAIR_LOCK:
        earliest = _indexed_history_queue().next_due() if _free_history_slots() else None
    return None if earliest is None else max(0.0, earliest - time.monotonic())


def maintain_gateway_history_repairs(*, limit: int = 4) -> int:
    """按线程独占消费有界通知。SQLite 串行短写，原文读取可重叠。"""
    if getattr(_HISTORY_REPAIR_IN_POOL, "active", False):
        # 修复作业里不能再发起一轮（池满时会在自己的池上互等）；在取作业之前拒绝，不留下占着运行位的作业。
        raise RuntimeError("history repair must not wait on its own worker pool")
    with _HISTORY_REPAIR_LOCK:
        maximum = min(max(0, limit), _free_history_slots())
        queue = _indexed_history_queue()
        jobs = queue.take(maximum, time.monotonic(), _HISTORY_REPAIR_RUNNING)
        for key, _, _ in jobs:
            _HISTORY_REPAIR_RUNNING.add(key)
    if len(jobs) == 1:
        _maintain_history_repair(jobs[0])
    elif jobs:
        # 同一轮至多并行上限个作业，全部完成后归还维护槽；作业在调用方上下文的副本里运行（与 3.14t 上新建线程继承上下文一致）。
        futures = []
        try:
            for job in jobs:
                futures.append(_HISTORY_REPAIR_WORKERS.submit(copy_context().run, _maintain_pooled_history_repair, job))
        except BaseException:
            # T4-05：提交失败的作业不会执行（池的提交是原子的）：它和之后没交出去的作业归还运行位、退回队列（期间若有
            #   新通知已重新入队，保留新的那条）；已交出去的照常做完，再上抛。
            with _HISTORY_REPAIR_LOCK:
                for key, store, failures in jobs[len(futures):]:
                    _HISTORY_REPAIR_RUNNING.discard(key)
                    _HISTORY_REPAIR_QUEUE.setdefault(key, (store, failures, 0.0, ""))
            dispatch_waiting_checkpoint()
            wait_futures(futures)
            raise
        wait_futures(futures)
        for future in futures:
            job_result(future)
    return len(jobs)


# 函数用途: 在池工位上跑一个修复作业，期间标记本线程在修复池内。
def _maintain_pooled_history_repair(job):
    _HISTORY_REPAIR_IN_POOL.active = True
    try:
        _maintain_history_repair(job)
    finally:
        _HISTORY_REPAIR_IN_POOL.active = False


def _maintain_history_repair(job):
    key, store, failures = job
    retry = busy = False
    error = ""
    try:
        progress = _catch_up_history_index(store, key[1])
        error = progress.get("repair_error_code", "")
        busy = progress.get("repair_retryable", False)
        retry = busy
        if not error and not request_history.history_repair_ready(progress):
            from .request_errors import GatewayHistoryPreparationPending

            progressed = (progress.get("source_advanced") is True
                          or GatewayHistoryPreparationPending({}, key[1], progress).progressed)
            busy = not progressed and progress.get("slice_deadline_reached") is True
            retry = progressed or busy
            if not retry:
                error = "GATEWAY_HISTORY_REPAIR_STALLED"
    except Exception as exc:
        error = request_history.history_repair_error_code(exc)
        retry = busy = request_history.history_repair_error_retryable(exc)
        if not retry:
            logger.warning("GATEWAY_HISTORY_BACKGROUND_REPAIR_FAILED thread=%s code=%s", key[1], error)
    finally:
        generation = _history_repair_generation(store) if error and not retry else ()
        with _HISTORY_REPAIR_LOCK:
            _HISTORY_REPAIR_RUNNING.discard(key)
            if retry:
                failures = min(failures + 1, 7) if busy else 0
                not_before = time.monotonic() + 0.05 * (2 ** failures) if busy else 0.0
                _HISTORY_REPAIR_QUEUE[key] = (store, failures, not_before, error)
            elif error:
                _HISTORY_REPAIR_QUEUE.pop(key, None)
                _HISTORY_REPAIR_FAILURES[key] = (error, generation)
                if len(_HISTORY_REPAIR_FAILURES) > _HISTORY_REPAIR_LIMIT:
                    _HISTORY_REPAIR_FAILURES.popitem(last=False)
            if not retry:
                _indexed_history_queue().completed(key)
            _HISTORY_REPAIR_IDLE.notify_all()
        dispatch_waiting_checkpoint()
        _notify_history_repairs()


def _catch_up_history_index(store, thread_id):
    progress: dict[str, object] = {}
    ledger = GatewayHistoryLedger(store)
    repair_dir = ledger.path.parent / "message_repairs"
    deadline = time.monotonic() + _HISTORY_REPAIR_SLICE_SECONDS
    stamp = request_history._legacy_source_stamp(repair_dir)
    with _HISTORY_REPAIR_LOCK:
        legacy_verified = stamp is None or _HISTORY_LEGACY_VERIFIED.get(str(ledger.path.parent)) == stamp
    migrated_owner = False
    use_runtime = ledger.uses_runtime_db
    present = None if use_runtime else _ledger_member(ledger.path)
    if present is not None and present.st_size:
        try:
            _ledger_read_state(ledger.path, thread_id, include_revision=True, retry=False)
        except DataCorruptionError as exc:
            if request_history.history_repair_error_code(exc) != "GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING":
                raise
            # 新账本在 WAL 事务提交前也可能尚未看到表；先排除同 owner 正在初始化。
            with locked_json_path(ledger.path, blocking=False):
                _ledger_read_state(ledger.path, thread_id, include_revision=True, retry=False)
    if not legacy_verified or (not use_runtime and (present is None or not present.st_size)):
        with ledger.connection(blocking=False, sqlite_timeout=_LEDGER_READ_TIMEOUT_SECONDS, durable=not legacy_verified) as conn:
            if not legacy_verified:
                # 排在同一 owner 锁后的线程须重核，不能重复消费目录游标。
                stamp = request_history._legacy_source_stamp(repair_dir)
                with _HISTORY_REPAIR_LOCK:
                    legacy_verified = stamp is None or _HISTORY_LEGACY_VERIFIED.get(str(ledger.path.parent)) == stamp
                if not legacy_verified:
                    request_history._repair_gateway_conversation_messages(
                        store, "", [], progress=progress, limit=_HISTORY_REPAIR_ENTRIES, deadline=deadline,
                        connection=conn, blocking=False, migrate_only=True,
                    )
                    if not progress.get("legacy_complete") or progress.get("repair_error"):
                        progress["slice_deadline_reached"] = time.monotonic() >= deadline
                        return progress
                    migrated_owner = True
                    with _HISTORY_REPAIR_LOCK:
                        key = str(ledger.path.parent)
                        stamp = progress["legacy_source_stamp"]
                        _HISTORY_LEGACY_VERIFIED[key] = stamp
                        _HISTORY_LEGACY_VERIFIED.move_to_end(key)
                        if len(_HISTORY_LEGACY_VERIFIED) > _HISTORY_REPAIR_LIMIT:
                            _HISTORY_LEGACY_VERIFIED.popitem(last=False)
    # 已有旧账本也要先增量安装覆盖修订表，不能令缺表变成成功。
    # 线程级 append lock 必须早于 per-thread ledger.connection() 获取，确保与请求/空闲修复同序。
    thread_lock = request_history._thread_append_lock(store, thread_id)
    if not thread_lock.try_acquire():
        progress.update(
            repair_error=True,
            repair_error_code="GATEWAY_HISTORY_THREAD_APPEND_BUSY",
            repair_retryable=True,
            slice_deadline_reached=False,
        )
        return progress
    try:
        with ledger.connection(blocking=False, sqlite_timeout=_LEDGER_READ_TIMEOUT_SECONDS, repair_thread=thread_id) as conn:
            if not use_runtime and not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='coverage_revision'").fetchone():
                conn.rollback()
                with ledger.connection(blocking=False, sqlite_timeout=_LEDGER_READ_TIMEOUT_SECONDS):
                    pass
                conn.execute("BEGIN")
            # 首次 owner 迁移有自己的切片；耗时不能吃掉本线程的首个索引切片。
            if migrated_owner:
                deadline = time.monotonic() + _HISTORY_REPAIR_SLICE_SECONDS
            request_history._repair_gateway_conversation_messages(
                store, thread_id, [], progress=progress, limit=_HISTORY_REPAIR_ENTRIES,
                deadline=deadline, connection=conn, blocking=False, legacy_verified=True,
                expected_legacy_stamp=stamp,
            )
    finally:
        thread_lock.release()
    if not progress.get("repair_error") and not request_history.history_repair_ready(progress):
        progress["slice_deadline_reached"] = time.monotonic() >= deadline
    return progress


def history_repair_worker_idle(timeout_seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    with _HISTORY_REPAIR_IDLE:
        return _HISTORY_REPAIR_IDLE.wait_for(lambda: not (_HISTORY_REPAIR_QUEUE or _HISTORY_REPAIR_RUNNING),
                                            timeout=max(0.0, deadline - time.monotonic()))


# LLM: 只投影结构化字段（来源、错误码、错误类型、覆盖），不带消息正文或路径；与 GATEWAY_CONTEXT_DEGRADED 同一筛选口径。
# 函数用途: 把本轮会降低上下文完整性的告警整理成结构化部分覆盖原因。
def _partial_coverage_reasons(warnings: list[dict]) -> tuple[dict[str, str], ...]:
    reasons: list[dict[str, str]] = []
    for warning in warnings:
        code = str(warning.get("code") or warning.get("error_code") or warning.get("category") or "")
        source = str(warning.get("context") or code or "unknown")
        if code in _COVERAGE_ONLY_WARNINGS or source in _COVERAGE_ONLY_WARNINGS:
            continue
        reason = {"source": source, "code": code, "error_type": str(warning.get("error_type") or ""),
                  "coverage": str(warning.get("coverage") or "partial")}
        for key in ("reason", "reason_code"):
            if warning.get(key):
                reason[key] = str(warning[key])
        if reason not in reasons:
            reasons.append(reason)
    return tuple(reasons)


# 函数用途: 用单调时钟成对计量单个会话上下文准备步骤的耗时（毫秒，保留一位小数）。
@contextmanager
def _measure_context_prep_step(steps: dict[str, float], name: str):
    started = time.monotonic()
    try:
        yield
    finally:
        steps[name] = round(max(0.0, (time.monotonic() - started) * 1000), 1)


def _mark_gateway_history_revision_changed(progress, load_errors) -> None:
    if ledger_identity_failed(progress.get("history_repair_cause")):
        return
    progress.update(verified_read_only=False, index_ready=False, covered_revision=None,
                    history_repair_cause="canonical_history_changed")
    _degrade(load_errors, {"code": "history_revision_changed", "coverage": "partial",
                           "context": "gateway.conversation.history_repair"})


# LLM: thread读取后按原repair/索引/来源/作用域顺序准备；同一view供摘要、原文与工具覆盖，defer仅推迟摘要及提交。
# 函数用途: 组装本轮历史、交付和目录；恢复轮带回已绑定范围的来源，候选不重复调用本入口。
def gateway_conversation_context(
    inputs: GatewayConversationLoadRequest,
    *,
    force_compact: bool = False,
) -> GatewayConversationContext:
    agent = inputs.agent
    spec = inputs.request.get("conversation")
    if not isinstance(spec, dict):
        return GatewayConversationContext()
    store = getattr(agent, "conversation_store", None)
    if store is None:
        return GatewayConversationContext(
            load_errors=({"error_code": "conversation_store_unavailable"},)
        )
    load_errors = _GatewayLoadErrors()
    thread, thread_error = _load_gateway_thread(inputs, store, spec)
    if thread_error is not None or thread is None:
        return GatewayConversationContext(
            load_errors=(thread_error or {"error_code": "thread_unavailable"},)
        )
    # 首绑的链接和会话索引分开提交。仅重启接管原请求时核对这一个编号，不在普通请求查历史。
    if (request_binding.gateway_request_is_active_turn_recovery(inputs.request, inputs.request_id)
            and not gateway_request_delegated_read_only(inputs.request)
            and inputs.request_id not in thread.active_task_ids):
        authority = request_binding.gateway_runtime_authority(inputs.request, inputs.request_id)
        if authority.get("task_id") == inputs.request_id:
            thread = store.tasks.recover_first_binding(thread, inputs.request_id)
    _bind_gateway_stream_identity(inputs, thread, include_model=True)
    steps: dict[str, float] = {}
    with _measure_context_prep_step(steps, "repair"):
        revision = store.messages.history_revision(thread.thread_id)
        repair_progress = _repair_gateway_history(
            store, thread.thread_id, load_errors, revision=revision,
            purpose=HistoryReadPurpose.PRE_EXECUTION if inputs.allow_history_defer else HistoryReadPurpose.STATUS,
        )
    scope = conversation_scope(agent, thread, spec)
    compact_timing: dict[str, object] = {}
    with _measure_context_prep_step(steps, "compact_load"):
        thread, history_rows, _history_token_budget, recent_operation_evidence, compact_source, compact_context = (
            _load_gateway_compact_context(
                replace(inputs, defer_compact=True),
                store,
                thread,
                force=force_compact,
                timing=compact_timing,
            )
        )
    if store.messages.history_revision(thread.thread_id, once_per_step=True) != revision:
        _mark_gateway_history_revision_changed(repair_progress, load_errors)
    if not inputs.defer_compact and repair_progress.get("verified_read_only"):
        thread, history_rows, _history_token_budget, recent_operation_evidence, compact_source, compact_context = (
            _load_gateway_compact_context(inputs, store, thread, force=force_compact, loaded=compact_source)
        )
    from ..conversation.technical_continuation import active_user_input_yield_parked_task_id

    goal_reports: dict[str, tuple[list, dict | None]] = {}
    loaded_tasks: dict[str, object] = {}
    load_task = partial(_load_request_task, store, loaded_tasks)
    with _measure_context_prep_step(steps, "history_source"):
        previous_turn = _PreviousUserTurnObserver()
        history_source = _gateway_history_source(
            history_rows, inputs.request_id,
            parked_task_id=active_user_input_yield_parked_task_id(store, thread, load_task=load_task),
            observer=previous_turn,
        )
        if inputs.defer_compact and not force_compact and compact_source is not None:
            # 压缩只收本轮历史选中的行：为这句话让路的定时任务，半截记录要留给它续跑，算进来还会和主前缀对不上，这句话就失败。
            # 强制压缩另有来源：它要带上本轮已经做完的几行。
            compact_source = replace(compact_source, messages=history_source.rows)
    with _measure_context_prep_step(steps, "artifacts"):
        recent_artifacts = request_history.gateway_recent_artifacts(agent, thread.thread_id, inputs.request_id, load_errors)
    delegated_read_only = gateway_request_delegated_read_only(inputs.request)
    with _measure_context_prep_step(steps, "goal"):
        thread_goal = None if delegated_read_only else _gateway_thread_goal(
            store, thread.thread_id, load_errors, goal_reports=goal_reports, loaded_tasks=loaded_tasks,
        )
    with _measure_context_prep_step(steps, "named_work"):
        named_work = _gateway_named_work(store, thread.thread_id, load_errors, goal_reports=goal_reports)
    with _measure_context_prep_step(steps, "workspace_task"):
        workspace_task = None if delegated_read_only else _gateway_workspace_task(
            store,
            thread,
            thread_goal,
            load_errors,
            request=inputs.request,
            request_id=inputs.request_id,
            load_task=load_task,
        )
    with _measure_context_prep_step(steps, "recent_task_workspaces"):
        recent_task_workspaces = _gateway_recent_task_workspaces(
            store,
            thread,
            workspace_task,
            load_errors,
            request_id=inputs.request_id,
            owner_run_root=getattr(getattr(agent, "home_paths", None), "owner_runs_dir", ""),
        )
    with _measure_context_prep_step(steps, "subagent_completions"):
        subagent_completions = _gateway_subagent_completion_context(
            store,
            thread.thread_id,
            workspace_task,
            load_errors,
        )
    if store.messages.history_revision(thread.thread_id) != revision:
        history_source = compact_source = None
        _mark_gateway_history_revision_changed(repair_progress, load_errors)
    if inputs.on_thread_loaded is not None and not force_compact and repair_progress.get("verified_read_only"):
        inputs.on_thread_loaded(thread)
    partial_reasons = _partial_coverage_reasons(load_errors.warnings)
    if partial_reasons:
        sources = sorted({reason["source"] for reason in partial_reasons})
        # 60TUI-2.5：日志带请求号与每个来源的错误类型/码，降级原因可按请求复原，不再只有来源名。
        logger.warning(
            "GATEWAY_CONTEXT_DEGRADED thread=%s request=%s sources=%s reasons=%s", thread.thread_id,
            inputs.request_id, ",".join(sources),
            ",".join(f"{reason['source']}:{reason['error_type'] or reason['code']}" for reason in partial_reasons),
            extra={"context_coverage": "partial", "context_partial_reasons": list(partial_reasons)},
        )
    total_ms = round(sum(steps.values()), 1)
    context_prep_steps_ms = _context_prep_steps_with_compact_parts(steps, compact_timing)
    compact_cache_hit = compact_timing.get("compact_cache_hit") is True
    if total_ms >= _CONTEXT_PREP_SLOW_LOG_MS:
        logger.warning(
            "GATEWAY_CONTEXT_PREP_SLOW thread=%s total_ms=%d steps=%s compact_read_file=%d compact_parse=%d "
            "compact_index_query=%d compact_cache_hit=%s compact_cache=%s",
            thread.thread_id,
            int(total_ms),
            ",".join(f"{k}:{int(v)}" for k, v in steps.items()),
            *(int(context_prep_steps_ms[name]) for name in _COMPACT_LOAD_PART_NAMES),
            "true" if compact_cache_hit else "false",
            str(compact_timing.get("compact_cache_mode") or "none"),
            extra={"context_prep_steps_ms": dict(context_prep_steps_ms), "compact_cache_hit": compact_cache_hit},
        )
    return GatewayConversationContext(
        thread_id=thread.thread_id,
        cwd=str(getattr(thread, "cwd", "") or ""),
        runtime_workspace_roots=tuple(
            str(item)
            for item in (getattr(thread, "runtime_workspace_roots", ()) or ())
            if str(item or "").strip()
        ),
        learning_source=_gateway_effective_learning_source(agent, thread),
        history_repair_progress=repair_progress,
        history_revision=revision,
        compact_summary=compact_context.view.summary,
        compact_operation_evidence=dict(compact_context.view.operation_evidence),
        compact_operation_evidence_ref=(
            _compact_operation_evidence_ref(agent, thread.thread_id)
            if compact_context.scope.kind == "thread" else ""
        ),
        recent_operation_evidence=recent_operation_evidence,
        compact_generation=thread.compact_generation,
        verbose_level=effective_verbose_level(thread, inputs.request),
        scope=scope,
        history_source=history_source,
        previous_user_turn=previous_turn.freeze(agent, thread.thread_id, inputs.request, inputs.request_id, scope),
        recent_artifacts=recent_artifacts,
        workspace_task=workspace_task,
        recent_task_workspaces=recent_task_workspaces,
        subagent_completions=subagent_completions,
        thread_goal=thread_goal,
        named_work=named_work,
        load_errors=tuple(load_errors),
        load_warnings=tuple(load_errors.warnings),
        compact_context=compact_context,
        compact_source=compact_source,
        prep_steps_ms=steps,
        context_prep_steps_ms=context_prep_steps_ms,
        compact_cache_hit=compact_cache_hit,
        partial_reasons=partial_reasons,
    )


# LLM: IC-R3-TIMELINE-STEPS：顶层步骤值原样复制，三个 Compact 子段紧随 compact_load；加载器未回填（替身或早退）时记 0.0。
# 函数用途: 生成含 Compact 三段拆分的上下文准备分步耗时（新字典，不改顶层 steps）。
def _context_prep_steps_with_compact_parts(steps: dict[str, float], compact_timing: dict[str, object]) -> dict[str, float]:
    result: dict[str, float] = {}
    for name, value in steps.items():
        result[name] = value
        if name == "compact_load":
            for part in _COMPACT_LOAD_PART_NAMES:
                raw = compact_timing.get(part)
                result[part] = round(float(raw), 1) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0.0
    return result


# LLM: 预检只绑定准确线程，不新增模型配置读取；车道内已进入该线程的选模作用域后再冻结标签，避免owner默认覆盖显式档案。
# 函数用途: 把原请求自己的会话及已冻结模型身份交给流出口，首次压缩也有来源。
def _bind_gateway_stream_identity(inputs, thread, *, include_model=False):
    bind = getattr(inputs.on_chunk, "bind_conversation_identity", None)
    if callable(bind):
        identity = {"producer": {"scope": "main", "agent_run_id": ""}}
        if include_model:
            identity["model_name"] = str(getattr(getattr(inputs.agent, "backend", None), "model_name", "") or "")
        bind(thread.thread_id, **identity)


# LLM: 入口把线程记录与排除名单合成一个有效来源事实：被排除的会话即使带可学投影也按不可学处理，
#   回合参数与子代理 spawn 继承同一判定；名单不可读或宿主形状不完整时保持原来源（提交侧仍会 fail-closed）。
# 函数用途: 计算网关入口冻结的有效学习来源投影；无法证明来源时返回 None。
def _gateway_effective_learning_source(agent: object, thread: object) -> dict[str, object] | None:
    source = thread_source_projection(getattr(thread, "learning_source", None))
    excluded_ids = _gateway_excluded_conversation_ids(agent)
    if excluded_ids and thread_is_excluded(thread, excluded_ids):
        return unknown_projection()
    return source


# LLM: 排除名单只按结构化通道绑定判定；名单不可读或宿主没有 owner policy 形状时返回空集合，
#   由提交侧的名单复核继续承担 fail-closed，不在入口制造第二套判定。
# 函数用途: 读取当前 owner 的学习排除会话 ID 集合。
def _gateway_excluded_conversation_ids(agent: object) -> frozenset[str]:
    home = getattr(agent, "home_paths", None)
    if home is None or not hasattr(home, "owner_memory_policy_json"):
        return frozenset()
    try:
        excluded, unreadable = curator_learning_exclusions(home)
    except Exception:  # noqa: BLE001 - 入口判定失败保持原来源，提交侧名单复核仍是权威
        return frozenset()
    return frozenset() if unreadable else excluded


# 只在宿主准备的普通请求中持久化，纳入原 metadata 请求指纹。
GATEWAY_DELEGATED_SCOPE_KEY = "host_delegated_scope.v1"


class GatewayDelegatedScopeError(ValueError):
    error_code = "DELEGATED_SCOPE_INVALID"


class GatewayDelegatedControlDenied(ValueError):
    error_code = "DELEGATED_SCOPE_DENIED"


def gateway_delegated_read_only(body: dict) -> bool:
    if "delegated_scope" not in body:
        return False
    raw = body["delegated_scope"]
    if type(raw) is not dict or set(raw) != {"mode"} or raw["mode"] != "read_only":
        raise GatewayDelegatedScopeError('delegated_scope 仅接受 {"mode":"read_only"}。请修正后重新提交。')
    return True


def gateway_request_delegated_read_only(request: dict) -> bool:
    metadata = request.get("metadata")
    if not isinstance(metadata, dict) or GATEWAY_DELEGATED_SCOPE_KEY not in metadata:
        return False
    return gateway_delegated_read_only({"delegated_scope": metadata[GATEWAY_DELEGATED_SCOPE_KEY]})


def revalidated_request_workspace(agent, request: dict, *, thread=None):
    from .workspace_scope import (
        GATEWAY_WORKSPACE_RECEIPT_KEY,
        GatewayWorkspaceScopeError,
        revalidate_gateway_workspace_receipt,
    )

    managed_personal = False
    if MANAGED_BUSINESS_INGRESS_KEY in request:
        from .managed_portal import managed_ingress_owner

        managed_personal = managed_ingress_owner(request) is not None
    if managed_personal and ("workspace" not in request or GATEWAY_WORKSPACE_RECEIPT_KEY not in request):
        raise GatewayWorkspaceScopeError("原受管请求缺少工作区声明或受理快照。请核对原回执和已接受的请求记录。")
    if GATEWAY_WORKSPACE_RECEIPT_KEY not in request:
        return None
    return revalidate_gateway_workspace_receipt(
        agent, request[GATEWAY_WORKSPACE_RECEIPT_KEY], request=request, thread=thread,
        managed_personal=managed_personal,
    )


def _same_moved_workspace(inputs, record, thread, *, precheck=False):
    """只在新受理与原线程路径不同时，逐根核对上次受理身份和原路径现在的落点。"""
    from ..common.opaque_id import is_opaque_id
    from ..tooling.registry_workspace import read_workspace_ref
    from .input_delivery_service import _prepared_input_matches, read_gateway_input_receipt
    from .paths import gateway_paths
    from .workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY, revalidate_gateway_workspace_receipt

    request = inputs.request
    if (not thread.cwd or not inputs.request_id or not thread.owner_id
            or thread.owner_id != request.get("owner_id") or thread.owner_id != inputs.agent.home_paths.owner_id):
        return False
    roots = list(thread.runtime_workspace_roots or (thread.cwd,))

    def current_paths_match():
        revalidate_gateway_workspace_receipt(inputs.agent, record, request={"workspace": {"cwd": thread.cwd, "roots": roots}})
        return True

    if precheck:
        return current_paths_match()
    prior = thread.last_user_request_id
    binding = None
    keys = ("channel", "channel_user_id", "channel_conversation_id")
    if not prior:
        # /new 只继承目录。未发言且未换过目录的后继，仅向同一通道已发表的前任取一次凭据。
        if (thread.last_user_message_id or thread.revision != 1
                or thread.metadata.get("user_activity_generation", 0) or thread.metadata.get("last_user_activity_request_id")):
            return False
        binding = [request["conversation"].get(key, "") for key in keys]
        parent, error = inputs.agent.conversation_store.threads.load_published_predecessor_report(thread, binding)
        if (error or parent is None or parent.cwd != thread.cwd or parent.workspace_root != thread.workspace_root
                or parent.runtime_workspace_roots != thread.runtime_workspace_roots):
            return False
        prior = parent.last_user_request_id
    if prior == inputs.request_id or not is_opaque_id(prior, kind="request_id"):
        return False
    paths = gateway_paths(inputs.agent)
    if request_binding.gateway_request_is_active_turn_recovery(request, inputs.request_id):
        # 只交接了队列租约时，尚未占用会话车道。原始受理必须已经是新址。
        predecessor = request_binding.gateway_runtime_recovery_predecessor(request, inputs.request_id)
        if (not predecessor or predecessor["lease_epoch"] >= request["lease_epoch"]
                or "conversation_claim" in request or "runtime_authority" in request
                or not is_opaque_id(inputs.request_id, kind="request_id")):
            return False
        accepted = read_gateway_input_receipt(paths, inputs.request_id, snapshot_only=True)
        if (accepted is None or not _prepared_input_matches(accepted, request)
                or accepted.prepared_request.get(GATEWAY_WORKSPACE_RECEIPT_KEY) != record):
            return False
    saved = read_gateway_input_receipt(paths, prior, snapshot_only=True)
    if saved is None or saved.prepared_request.get("owner_id") != thread.owner_id:
        return False
    if binding is not None:
        source = saved.prepared_request.get("conversation")
        if not isinstance(source, dict) or [source.get(key, "") for key in keys] != binding:
            return False
    old = saved.prepared_request.get(GATEWAY_WORKSPACE_RECEIPT_KEY)
    if not isinstance(old, dict) or old.get("workspace_path") != thread.cwd or old.get("workspace_roots") != roots:
        return False
    previous = read_workspace_ref(old.get("workspace_ref"))
    if (previous is None or previous.roots != tuple(dict.fromkeys(map(Path, (thread.cwd, *roots))))
            or previous.root_identities != read_workspace_ref(record["workspace_ref"]).root_identities):
        return False
    return current_paths_match()


# LLM: 与控制入口共用workspace_scope；真实用户request在等待车道前记活动（不用等的随用户消息一起记），同request重复加载不增代，
#   后台原文不走此入口。
# 函数用途: 校验普通请求的执行目录并读取或绑定 canonical 会话线程。
def _load_gateway_thread(
    inputs: GatewayConversationLoadRequest,
    store: object,
    spec: dict,
) -> tuple[object | None, dict | None]:
    """Load the scoped thread without mixing persistence errors into prompt assembly."""
    from .workspace_scope import GatewayWorkspaceScopeError, require_gateway_workspace_thread

    receipt = revalidated_request_workspace(inputs.agent, inputs.request)
    validate = {}
    validate_existing = {}
    allow_initial_workspace = False
    if receipt is None:
        cwd, runtime_workspace_roots = gateway_request_workspace_scope(inputs.agent, inputs.request)
    else:
        cwd, runtime_workspace_roots = receipt["workspace_path"], tuple(receipt["workspace_roots"])
        validate = {"validate": partial(require_gateway_workspace_thread, receipt)}
        allow_initial_workspace = MANAGED_BUSINESS_INGRESS_KEY not in inputs.request
        confirm_move = partial(_same_moved_workspace, inputs, receipt) if allow_initial_workspace else None
        validate_existing = {"validate_existing": partial(
            require_gateway_workspace_thread, receipt, allow_metadata_unbound=allow_initial_workspace,
            confirm_move=confirm_move)}
    explicit_tid = str(spec.get("thread_id") or "").strip()
    if explicit_tid:
        thread, error = store.threads.load_report(explicit_tid)
        if error is not None or thread is None:
            return None, error or {"error_code": "thread_unavailable"}
        if allow_initial_workspace and not thread.cwd:
            thread = store.threads.bind_initial_workspace(
                thread.thread_id, cwd=cwd, roots=runtime_workspace_roots,
                validate=validate_existing["validate_existing"],
            )
        elif allow_initial_workspace and (thread.cwd != cwd
                                          or (thread.runtime_workspace_roots or (thread.cwd,)) != runtime_workspace_roots):
            def follow_move(latest):
                require_gateway_workspace_thread(receipt, latest, confirm_move=confirm_move)
                return replace(latest, cwd=cwd, workspace_root=cwd, runtime_workspace_roots=runtime_workspace_roots)

            thread = store.threads.update_atomic(thread.thread_id, follow_move)
        if validate:
            validate["validate"](thread)
        thread = store.threads.adopt_verbose_default(thread, initial_verbose_settings(
            getattr(inputs.agent, "config", None), inputs.request, channel=str(spec.get("channel") or "")), **validate)
        if inputs.request_id and (validate or not inputs.defer_activity):
            thread = store.threads.record_user_activity(thread.thread_id, request_id=inputs.request_id, **validate)
        return thread, None
    try:
        if allow_initial_workspace:
            # 先核对候选户和路径，原受理回执留给锁内最新线程核一次。
            validate_existing["precheck_existing"] = partial(
                require_gateway_workspace_thread, receipt, allow_metadata_unbound=True,
                confirm_move=partial(confirm_move, precheck=True))
        thread = store.threads.get_or_create(
            {
                **initial_verbose_settings(getattr(inputs.agent, "config", None), inputs.request, channel=str(spec.get("channel") or "")),
                "canonical_user_id": str(spec.get("canonical_user_id") or "local-agent"),
                "owner_id": str(
                    getattr(getattr(inputs.agent, "home_paths", None), "owner_id", "") or ""
                ),
                "owner_home": str(
                    getattr(getattr(inputs.agent, "home_paths", None), "owner_home_dir", "") or ""
                ),
                "channel": str(spec.get("channel") or "chat"),
                "channel_conversation_id": str(spec.get("channel_conversation_id") or ""),
                "channel_user_id": str(spec.get("channel_user_id") or "local-cli"),
                "title": inputs.prompt[:80] or inputs.request_id,
                "cwd": cwd,
                "runtime_workspace_roots": runtime_workspace_roots,
                # 网关前台请求是用户对话入口；线程创建时写入可学来源，已有线程保持原来源不覆盖。
                "learning_source": user_dialogue_projection(),
            },
            **validate_existing,
        )
        if inputs.request_id and (validate or not inputs.defer_activity):
            thread = store.threads.record_user_activity(thread.thread_id, request_id=inputs.request_id, **validate)
    except GatewayWorkspaceScopeError:
        raise
    except Exception as exc:
        return None, runtime_error_report(exc, context="gateway.conversation.thread")
    return thread, None


# LLM: Gateway预检与压缩共用已登记的请求中断；用户停止原样透传，压缩失败保留自己的类型化错误码，不得误报成会话记录损坏。
# 原宿主传入的同片展示面沿原入口使用；普通preflight构造原默认面，不从thread重建选择。
# defer只读固定完整尾界的范围来源；逐行selector不得重排行，错误保留原因，普通入口沿同一来源压缩。
# Compact与主种子共用history_row_selected，排除后台审计/非聊天；force=False排除当前请求中段，force=True保留同请求已完成检查点并剥离未提交尾部。
# 函数用途: 加载同源历史并冻结给自动压缩；可延后准备，停止与坏原文不降级为空。
def _load_gateway_compact_context(
    inputs: GatewayConversationLoadRequest,
    store: object,
    thread: object,
    *,
    force: bool = False,
    loaded: ConversationCompactSource | None = None,
    timing: dict[str, object] | None = None,
) -> tuple[object, object, int, dict[str, object], ConversationCompactSource | None, AppliedCompactContext]:
    """Prepare compact state and preserve the original thread on a reported failure."""
    try:
        scope = THREAD_COMPACT_SCOPE
        # LLM: 与_gateway_history_source共用唯一选择规则（history_row_selected）；显式force压缩保留同请求已完成检查点并由
        #   _without_current_request_suffix切尾部未提交user。R3-2：选择器与增量缓存派生由同一计划的请求号构造，不会漂移；
        #   替身加载器忽略 gateway_plan 时行为与原来相同。
        plan = GatewayCompactLoadPlan(current_request_id="" if force else inputs.request_id, timing=timing)
        source = loaded if loaded is not None else load_conversation_compact_source(
            inputs.agent, store, thread, exclude_request_id=inputs.request_id,
            scope=scope, selector_factory=plan.selector_factory, gateway_plan=plan,
        )
        # 真实来源以 source.thread 为准；缺少该字段的旧只读适配器保留输入，不遮住 prepare 的类型化失败。
        source_thread = source.thread if hasattr(source, "thread") else thread
        if inputs.defer_compact:
            return (source_thread, source.messages, source.policy.trigger_tokens,
                    source.recent_operation_evidence, source, source.compact_context)
        compact = prepare_conversation_context(
            inputs.agent,
            store,
            source_thread,
            options=ConversationCompactOptions(
                current_prompt=inputs.prompt,
                exclude_request_id=inputs.request_id,
                source=source,
                force=force,
                progress_callback=_gateway_compact_progress_callback(
                    inputs.on_chunk, store=store, thread=source_thread,
                ),
                interrupt_check=is_interrupted,
                model_surface=_gateway_compact_model_surface(inputs, source),
            ),
        )
    except InterruptedError:
        raise
    except Exception as exc:
        from ..conversation.compact_guard import ConversationCompactError, compact_exception_code

        # 压缩失败不是 transcript 损坏；保留独立错误码且让原始异常留在诊断链。
        raise ConversationCompactError(
            "上下文压缩未完成，原始会话记录保留不变", code=compact_exception_code(exc)
        ) from exc
    application = source.compact_context
    if compact.compacted:
        application = AppliedCompactContext(
            compact.thread.thread_id, scope,
            resolve_compact_summary_view(inputs.agent, compact.thread, scope),
        )
    return (
        compact.thread,
        compact.messages,
        compact.trigger_tokens,
        dict(compact.recent_operation_evidence or {}),
        None,
        application,
    )


# LLM: 冻结与主种子共用的Gateway投影规则和时刻，Compact只消费这份历史；不生成权限或另筛正文。
# 函数用途: 让自动preflight取得同时间主历史来源，动态尾项始终在覆盖终点之后。
def _gateway_compact_model_surface(inputs, source):
    surface = inputs.model_surface or ConversationCompactModelSurface(
        prompt_files=tuple(str(item) for item in inputs.request.get('prompt_files', []) if str(item or '').strip()),
        context_scope='conversation', loaded_tool_names=tuple(inputs.loaded_tool_names),
    )
    return replace(surface, history_source=freeze_history_source(
        source.messages, project_row=history_projection.project_history_row,
    ))


# LLM: 完整结构化账本留在所有者本地且只追加，提示只接收有界投影及准确引用；与大工具输出共用引用优先规则，
# 防止历史验证记录把固定提示前缀越撑越大。
# 函数用途: 返回当前会话完整 Compact 操作证据的 owner 内路径，供模型按需读取而非常驻展开。
def _compact_operation_evidence_ref(agent: object, thread_id: str) -> str:
    home = getattr(agent, "home_paths", None)
    root = str(getattr(home, "owner_compact_dir", "") or "").strip()
    if not root or not str(thread_id or "").strip():
        return ""
    path = Path(root) / "conversations" / f"{thread_id}.jsonl"
    return str(path) if path.is_file() else ""


def _gateway_goal_report(
    store: object,
    thread_id: str,
    goal_reports: dict[str, tuple[list, dict | None]] | None,
) -> tuple[list, dict | None]:
    reports = {} if goal_reports is None else goal_reports
    if thread_id not in reports:
        reports[thread_id] = store.goals.list_report(thread_id)
    return reports[thread_id]


def _load_request_task(
    store: object,
    loaded_tasks: dict[str, object],
    task_id: str,
) -> object:
    if task_id not in loaded_tasks:
        loaded_tasks[task_id] = store.tasks.load(task_id)
    return loaded_tasks[task_id]


def _is_detached_goal_task(
    store: object,
    loaded_tasks: dict[str, object],
    task_id: str,
) -> bool:
    link = _load_request_task(store, loaded_tasks, task_id)
    return link is not None and str(link.cancellation_scope or "") == "detached"


# LLM: 当前目标由任务执行范围决定並透传权威 revision，不以名字或后台剩余数量选取；独立 Goal 仍由精确身份续跑。
# 函数用途: 给前台注入唯一属于前台的未结束目标及修订号，避免后台只剩一项时误占前台或导致加载失败。
def _gateway_thread_goal(
    store: object,
    thread_id: str,
    load_errors: list[dict],
    *,
    goal_reports: dict[str, tuple[list, dict | None]] | None = None,
    loaded_tasks: dict[str, object] | None = None,
) -> dict[str, object] | None:
    try:
        goals, error = _gateway_goal_report(store, thread_id, goal_reports)
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.goal"))
        return None
    if error is not None:
        _degrade(load_errors, error)
        return None
    unfinished = [goal for goal in goals if str(getattr(goal, "status", "") or "") != "complete"]
    tasks = {} if loaded_tasks is None else loaded_tasks
    try:
        unfinished = [
            goal for goal in unfinished
            if not _is_detached_goal_task(store, tasks, goal.task_id)
        ]
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.goal_task"))
        return None
    if len(unfinished) != 1:
        return None
    goal = unfinished[0]
    return {
        "goal_id": str(getattr(goal, "goal_id", "") or ""),
        "revision": getattr(goal, "revision", None),
        "task_id": str(getattr(goal, "task_id", "") or ""),
        "name": str(getattr(goal, "name", "") or ""),
        "objective": str(getattr(goal, "objective", "") or ""),
        "status": str(getattr(goal, "status", "") or ""),
        "token_budget": getattr(goal, "token_budget", None),
        "tokens_used": int(getattr(goal, "tokens_used", 0) or 0),
        "time_used_seconds": int(getattr(goal, "time_used_seconds", 0) or 0),
    }


# LLM: 名称投影只来自本 thread 的任务/目标记录，不能据剩余数量或文字替当前回合选目标。
# 函数用途: 读取仍未结束的命名工作供模型理解指代；读取失败保留结构化错误。
def _gateway_named_work(
    store: object,
    thread_id: str,
    load_errors: list[dict],
    *,
    goal_reports: dict[str, tuple[list, dict | None]] | None = None,
) -> tuple[dict[str, str], ...]:
    """Project only active user-visible names, never an implicit current objective."""
    try:
        goals, goal_error = _gateway_goal_report(store, thread_id, goal_reports)
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.named_work"))
        return ()
    if goal_error is not None:
        _degrade(load_errors, goal_error)
        return ()
    items = [
        {
            "kind": "goal",
            "name": str(getattr(goal, "name", "") or "").strip(),
            "status": str(getattr(goal, "status", "") or "").strip().lower(),
        }
        for goal in goals
        if str(getattr(goal, "name", "") or "").strip()
        and str(getattr(goal, "status", "") or "").strip().lower() != "complete"
    ]
    return tuple(
        sorted(
            items,
            key=lambda item: (item["kind"], item["name"].casefold()),
        )
    )


# LLM: 前台续接消费子代理生命周期唤醒所发布的同一有界完成信封；准确根及父身份选择直属孩子，正文不决定归属。
# 即使持久观察中存在 runner_result_json 或 output_json，也必须保持私有。
# 函数用途: 从会话观察账本提取当前根任务直属子代理的最终回复和交付引用，让后续聊天无需猜目录。
def _gateway_subagent_completion_context(
    store: object,
    thread_id: str,
    workspace_task: GatewayWorkspaceSelection | None,
    load_errors: list[dict],
) -> dict[str, object]:
    workspace_task_id = str(getattr(workspace_task, "task_id", "") or "").strip()
    if not workspace_task_id:
        return {}
    try:
        observations, errors, coverage = store.observations.recent_window_report(thread_id, limit=128)
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.subagent_completions"))
        return {}
    for error in errors:
        if isinstance(error, dict):
            _degrade(load_errors, error)
    # 未处理回执属于当前义务，不能被后续普通状态事件挤出历史展示窗口。
    try:
        pending, pending_errors = store.observations.unhandled_requiring_main_report(thread_id)
    except Exception as exc:
        pending, pending_errors = [], [runtime_error_report(
            exc, context='gateway.conversation.subagent_completions.pending')]
    for error in pending_errors:
        _degrade(load_errors, error)
    coverage = {**coverage, 'pending_coverage': 'unknown' if pending_errors else 'complete'}
    observations = list({event.observation_id: event for event in (*observations, *pending)}.values())
    # 近期回执可指向窗口外的旧根；准确读取其canonical链接并核同目录，不能漏掉迟到交付。
    roots = tuple(dict.fromkeys(root for event in observations
                                if getattr(event, 'event_type', '') == 'subagent_runner_finished'
                                if (root := str(getattr(event, 'root_task_id', '') or '').strip())))
    root_task_ids = _gateway_workspace_lineage_task_ids(
        store, thread_id, workspace_task, load_errors, required_task_ids=roots,
    )
    if not root_task_ids:
        return {}
    context, issues = subagent_completion_context_from_observations(
        observations,
        root_task_ids=root_task_ids,
        workspace_task_id=workspace_task_id,
        # 子代理完成回执最多展示几条：超出部分只保留计数摘要，防止对话上下文被完成列表撑爆。
        visible_limit=DEFAULT_VISIBLE_SUBAGENT_COMPLETION_COUNT,
    )
    for issue in issues:
        _degrade(load_errors, runtime_error_report(ValueError(issue), context="gateway.conversation.subagent_completions"))
    if not context and (coverage.get('history_coverage') != 'complete' or pending_errors):
        context = {'schema': CONVERSATION_SUBAGENT_COMPLETIONS_SCHEMA_VERSION,
                   'workspace_task_id': workspace_task_id, 'completion_root_task_ids': [],
                   'total': 0, 'visible_count': 0, 'omitted_count': 0, 'items': []}
    if context:
        # 计数只描述当前义务和已观察窗口；空窗口也保留未知覆盖，不能冒充全部已交付。
        context['coverage'] = coverage
    return context


# LLM: 前台续接分配新任务身份但保留原规范任务工作区，只有任务链接准确路径相等才能连接谱系；提示正文和cwd不参与。
# 独立命名工作仍不属于普通谱系；单次调用缓存原 task_path 字符串，避免重复链接反复调用 Path.resolve(strict=True)。
# 函数用途: 找出当前持续工作目录在同一 thread 中使用过的结构化主任务 id，按原始路径去重复用路径解析结果。
def _gateway_workspace_lineage_task_ids(
    store: object,
    thread_id: str,
    workspace_task: GatewayWorkspaceSelection | None,
    load_errors: list[dict],
    *,
    required_task_ids: tuple[str, ...] = (),
) -> set[str]:
    current_task_id = str(getattr(workspace_task, "task_id", "") or "").strip()
    task_path = _existing_gateway_workspace_path(getattr(workspace_task, "task_path", ""))
    if not current_task_id or not task_path:
        return set()
    try:
        links, errors = _gateway_task_links(
            store, thread_id, load_errors, required_task_ids=(current_task_id, *required_task_ids),
        )
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.subagent_completion_lineage"))
        return {current_task_id}
    for error in errors:
        if isinstance(error, dict):
            _degrade(load_errors, error)
    resolved_cache: dict[str, str] = {"": ""}

    # LLM: Gateway请求路径解析；只使用既有任务链接，不由路径字符串扩大owner范围，联测预检。
    # 函数用途: 解析任务链接中的真实路径，失效链接不扩大执行范围。
    def _resolved_link_path(raw_value: object) -> str:
        key = str(raw_value or "").strip()
        if key not in resolved_cache:
            resolved_cache[key] = _existing_gateway_workspace_path(key)
        return resolved_cache[key]

    selected = {
        str(getattr(link, "task_id", "") or "").strip()
        for link in links
        if str(getattr(link, "task_id", "") or "").strip()
        if str(getattr(link, "cancellation_scope", "") or "").strip().lower() != "detached"
        if _resolved_link_path(getattr(link, "task_path", "")) == task_path
    }
    selected.add(current_task_id)
    return selected


# LLM: 工作区执行只跟随准确绑定请求、未结束目标或当前活动任务；终态固定指针只是展示和导航状态，不得选择新回合。
# 函数用途: 为本轮选择仍有执行权的精确任务目录；普通终态任务不会自动吸附下一项工作。
def _gateway_workspace_task(
    store: object,
    thread: object,
    thread_goal: dict[str, object] | None,
    load_errors: list[dict],
    *,
    request: object = None,
    request_id: str = "",
    load_task: Callable[[str], object] | None = None,
) -> GatewayWorkspaceSelection | None:
    thread_id = str(getattr(thread, "thread_id", "") or "").strip()
    exact_id = request_binding.gateway_bound_request_task_id(
        request, request_id=request_id, thread_id=thread_id,
    )
    goal_id = str((thread_goal or {}).get('task_id') or '').strip()
    try:
        # 真正丢失的旧成员可降级；从未登记的绑定不能被required窗口制造成“历史缺失”。
        required = tuple(value for value in (exact_id, goal_id)
                         if value and store.tasks.contains_task(thread_id, value))
        links, errors = _gateway_task_links(
            store, thread_id, load_errors, required_task_ids=required,
        )
    except Exception as exc:
        load_errors.append(runtime_error_report(exc, context="gateway.conversation.workspace_task"))
        return None
    active_task_ids = set(getattr(thread, "active_task_ids", ()))
    for error in errors:
        if not isinstance(error, dict):
            continue
        task_id = error.get("task_id")
        if not task_id or (task_id in active_task_ids and error.get("error_type") != "FileNotFoundError"):
            load_errors.append(error)
        else:
            _degrade(load_errors, error)
    from ..conversation.task_promotion import is_reusable_conversation_workspace

    # 已确认丢失的精确链接不再选目录；未知绑定、非缺失损坏仍沿原拒绝边界。
    missing_ids = {error.get("task_id") or error.get("id")
                   for error in (*errors, *getattr(load_errors, "warnings", ())) if isinstance(error, dict)
                   if error.get("error_type") == "FileNotFoundError" or error.get("code") == "missing_historical_task_link"}
    if missing_ids:
        exact_id = request_binding.gateway_bound_request_task_id(request, request_id=request_id, thread_id=thread_id)
        if not exact_id and (thread_goal or {}).get("status") == "active":
            exact_id = str(thread_goal.get("task_id") or "").strip()
        if exact_id and exact_id in missing_ids:
            return None

    # A detached named task owns its own execution lane and workspace.  It may
    # remain active while the parent conversation starts unrelated work, so it
    # must never become the parent turn's implicit cwd merely because it was the
    # last task to materialize a directory.
    selectable = [
        link
        for link in links
        if is_reusable_conversation_workspace(link)
        and str(getattr(link, "cancellation_scope", "") or "").strip().lower() != "detached"
    ]
    selected, strict_selection = _select_gateway_workspace_link(
        selectable=selectable,
        thread=thread,
        thread_goal=thread_goal,
        request=request,
        request_id=request_id,
        store=store,
        load_task=load_task,
    )
    if selected is None:
        return None
    configured_task_path = str(getattr(selected, "task_path", "") or "").strip()
    task_path = _existing_gateway_workspace_path(configured_task_path)
    if not task_path:
        # 会话运行时 keeps a Goal as a thread overlay and does not require it to materialize a
        # workspace before the first real file/tool action. An exact Goal link with an
        # empty path is therefore valid and the next foreground turn stays in the thread cwd.
        # A non-empty path that disappeared is still an objective persistence failure.
        if strict_selection and configured_task_path:
            load_errors.append(
                runtime_error_report(
                    ValueError(
                        "selected conversation workspace path is missing or not a directory: "
                        f"{getattr(selected, 'task_id', '')}"
                    ),
                    context="gateway.conversation.workspace_task",
                )
            )
        return None
    from ..conversation.task_promotion import conversation_task_execution_state

    execution = conversation_task_execution_state(
        store,
        thread_id,
        str(getattr(selected, "task_id", "") or ""),
    )
    return GatewayWorkspaceSelection(
        task_id=str(getattr(selected, "task_id", "") or ""),
        status=str(getattr(selected, "status", "") or ""),
        goal=str(getattr(selected, "goal", "") or ""),
        task_path=task_path,
        execution_running=execution.get("running") is True,
        execution_state_available=execution.get("state_available") is True,
        execution_sources=tuple(str(item) for item in execution.get("sources", []) if str(item)),
    )


# LLM: 精确请求可恢复原现场；新消息只绑定 active Goal，不将暂停目标或历史 sticky 指针视作执行授权。
# 函数用途: 按结构化任务归属选择工作区，暂停后的普通聊天仍能进行且不恢复目标。
def _select_gateway_workspace_link(
    *,
    selectable: list[object],
    thread: object,
    thread_goal: dict[str, object] | None,
    request: object,
    request_id: str,
    store: object = None,
    load_task: Callable[[str], object] | None = None,
) -> tuple[object | None, bool]:
    allowed = {
        str(getattr(link, "task_id", "") or "").strip(): link for link in selectable
    }
    exact_request_task_id = request_binding.gateway_bound_request_task_id(
        request,
        request_id=request_id,
        thread_id=str(getattr(thread, "thread_id", "") or ""),
    )
    if exact_request_task_id:
        return _required_gateway_workspace_link(
            allowed,
            exact_request_task_id,
            source="bound request",
        ), True
    goal_task_id = str((thread_goal or {}).get("task_id") or "").strip()
    if goal_task_id and (thread_goal or {}).get("status") == "active":
        return _required_gateway_workspace_link(
            allowed,
            goal_task_id,
            source="thread goal",
        ), True
    if goal_task_id:
        allowed.pop(goal_task_id, None)
        selectable = [link for link in selectable if getattr(link, "task_id", "") != goal_task_id]
    from ..conversation.technical_continuation import active_user_input_yield_parked_task_id

    # 为用户回合让出车道的定时执行仍是 active，等续跑接着做；隐式选择不接管它（S11）。
    parked_task_id = active_user_input_yield_parked_task_id(store, thread, load_task=load_task)
    if parked_task_id:
        allowed.pop(parked_task_id, None)
        selectable = [link for link in selectable if getattr(link, "task_id", "") != parked_task_id]
    sticky_id = str(getattr(thread, "workspace_task_id", "") or "").strip()
    sticky = allowed.get(sticky_id)
    if sticky is not None and _gateway_workspace_link_active(sticky):
        return sticky, True
    active = [link for link in selectable if _gateway_workspace_link_active(link)]
    return (active[0], True) if len(active) == 1 else (None, False)


# LLM: 必需任务绑定不可用是执行状态冲突，不是聊天历史损坏；不能换目录猜测恢复。
# 函数用途: 精确链接缺失或已取消时返回独立诊断，避免误报会话记录不可读。
def _required_gateway_workspace_link(
    allowed: dict[str, object],
    task_id: str,
    *,
    source: str,
) -> object | None:
    selected = allowed.get(str(task_id or "").strip())
    if selected is not None:
        return selected
    from .request_errors import ConversationTaskBindingError

    raise ConversationTaskBindingError(f"{source} workspace task is missing or not reusable: {task_id}")


# LLM: 只有 active 表示普通新回合仍属于活动执行；interrupted 和 completed 在这里均为终态，必须有准确请求或目标绑定，或准确写路径才可续接。
# 函数用途: 判断任务链接是否仍在执行中，避免完成或中断任务自动吸附普通新消息。
def _gateway_workspace_link_active(link: object) -> bool:
    return str(getattr(link, "status", "") or "").strip().lower() == "active"


# 旧任务目录经常已经退役。先看完整路径，存在时才共用上级核对，部署根别名仍须排除户内换链。
def _existing_gateway_workspace_path(value: object, *, exclude: Path | None = None) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        target = Path(text).expanduser()
        # 户内运行记录即使存在也不展示，换链也过不了下方的户内检查。含上跳的路径仍按实际位置判断。
        if exclude is not None and ".." not in target.parts and target.is_relative_to(exclude):
            return ""
        info = entry(target)
        if info is None or not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            return ""
        path = step_real_path(target, strict=True)
        if path != target:
            # 项目搬走后在原处留一个链接是正常用法，照旧认它指到的目录。个人目录里面的链接由这一句拒绝。
            require_owner_directory(target)
            if not path.is_dir():
                return ""
    except OSError:  # absent: 缺失、不可达或换链的目录均不再作为可用工作区。
        return ""
    return str(path)


# LLM: 此有界投影只暴露同一所有者及线程的规范已完成任务目录，供发现而非选择工作区或授权执行；
# 准确工具路径仍须通过作用域检查，规范内部运行记录不是业务目录。
# 函数用途: 列出同会话真实业务目录候选，排除内部执行记录，避免续作时去 runs 里误找源码。
def _gateway_recent_task_workspaces(
    store: object,
    thread: object,
    workspace_task: GatewayWorkspaceSelection | None,
    load_errors: list[dict],
    *,
    request_id: str,
    owner_run_root: object = "",
) -> tuple[dict[str, str], ...]:
    thread_id = str(getattr(thread, "thread_id", "") or "").strip()
    owner_home_text = str(getattr(thread, "owner_home", "") or "").strip()
    try:
        owner_home = step_real_path(Path(owner_home_text).expanduser(), strict=True)
    except (OSError, RuntimeError, ValueError):
        return ()
    if not thread_id or not owner_home.is_dir():
        return ()
    try:
        links, errors = _gateway_task_links(store, thread_id, load_errors)
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.recent_task_workspaces"))
        return ()
    for error in errors:
        if isinstance(error, dict):
            _degrade(load_errors, error)
    current_task_id = str(getattr(workspace_task, "task_id", "") or "").strip()
    current_path = _existing_gateway_workspace_path(
        getattr(workspace_task, "task_path", "")
    )
    rows: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    run_root = _existing_gateway_workspace_path(owner_run_root)
    internal = Path(run_root) if run_root and owner_home_by_layout(Path(run_root)) == owner_home else None
    ordered = sorted(
        links,
        key=lambda link: (
            float(getattr(link, "created_at", 0.0) or 0.0),
            str(getattr(link, "task_id", "") or ""),
        ),
        reverse=True,
    )
    for link in ordered:
        task_id = str(getattr(link, "task_id", "") or "").strip()
        status = str(getattr(link, "status", "") or "").strip().lower()
        if status != "completed" or task_id in {request_id, current_task_id}:
            continue
        if str(getattr(link, "cancellation_scope", "") or "").strip().lower() == "detached":
            continue
        task_path = _existing_gateway_workspace_path(link.task_path, exclude=internal)
        if not task_path or task_path == current_path or task_path in seen_paths:
            continue
        if not path_is_within(Path(task_path), owner_home):
            continue
        # 内部执行记录不是用户业务项目；不要把 runs/<日期>/<hash> 当成旧代码所在地。
        if run_root and path_is_within(Path(task_path), Path(run_root)):
            continue
        goal = " ".join(str(getattr(link, "goal", "") or "").split())[:160]
        rows.append(
            {
                "task_id": task_id,
                "task_path": task_path,
                "status": status,
                "goal": goal,
            }
        )
        seen_paths.add(task_path)
        if len(rows) >= _MAX_RECENT_TASK_WORKSPACES_COUNT:
            break
    return tuple(rows)


# LLM: 完整历史只冻结选择结果与原单行投影规则，不物化正文；选择沿 history_projection 唯一规则，范围只裁决这一次。
# 函数用途: 把本轮已裁决的历史行变成只读来源，交给会话种子在发送边界重放。
def _gateway_history_source(
    history_rows: object,
    request_id: str,
    *,
    parked_task_id: str = "",
    observer: _PreviousUserTurnObserver | None = None,
) -> ConversationHistorySource:
    select = partial(history_projection.history_row_selected, current_request_id=request_id,
                     parked_task_id=parked_task_id)
    return freeze_history_source(
        history_rows,
        project_row=history_projection.project_history_row,
        select=select if observer is None else observer.wrap(select),
    )


# LLM: 只观察宿主原选择规则已放行的行（与主种子同一遍读取），不额外读文件、不改选择结果；只留最后一条用户行的
#   有界预览与消息 ID，正文不缓存。压缩摘要不是历史行，当前请求自己的用户行已被选择规则排除，所以不会被当成上一轮。
# 类用途: 在冻结历史来源时顺手记下紧邻的上一条用户消息，供本轮召回做第二路有界词面查询。
class _PreviousUserTurnObserver:
    # 函数用途: 初始化为空观察结果。
    def __init__(self) -> None:
        self.preview = ""
        self.message_id = ""

    # 函数用途: 包一层原选择规则，选中的用户行顺手记下有界预览，返回值与原规则完全相同。
    def wrap(self, select):
        def observed(row) -> bool:
            selected = select(row)
            if selected and str(getattr(row, "role", "") or "").strip().lower() == "user":
                text = str(getattr(row, "content", "") or "")[:PREVIOUS_USER_TURN_PREVIEW_MAX_CHARS * 4]
                self.preview = " ".join(text.split())[:PREVIOUS_USER_TURN_PREVIEW_MAX_CHARS]
                self.message_id = str(getattr(row, "message_id", "") or "")
            return selected

        return observed

    # LLM: 群 owner 的历史行不带逐条发言人身份，无法证明上一条是同一成员说的，所以不冻结；系统任务、IM 任务回执和
    #   插件请求不是用户对话轮，也不冻结。发起人沿 actor_from_scope 同一规则（本地通道为空），召回前再按
    #   owner/request/actor 复核。
    # 函数用途: 把观察结果冻结成带 owner/thread/request/actor 身份的 PreviousUserTurn，没有合格行时返回 None。
    def freeze(self, agent, thread_id: str, request: dict, request_id: str, scope) -> PreviousUserTurn | None:
        from ..conversation.channels import supports_transcript_delivery

        home = getattr(agent, "home_paths", None)
        metadata = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
        if (not self.preview or not thread_id or not request_id or getattr(home, "owner_kind", "") == "group"
                or request.get("system_task") or request.get("host_im_task_ack") or request.get("source") == "plugin"
                or metadata.get("plugin_execution_policy")):
            return None
        channel = getattr(scope, "channel", "") if scope is not None else ""
        actor_id = ("" if scope is None or supports_transcript_delivery(channel)
                    else str(getattr(scope, "channel_user_id", "") or ""))
        return PreviousUserTurn(preview=self.preview, owner_id=str(getattr(home, "owner_id", "") or ""),
                                thread_id=thread_id, request_id=request_id, actor_id=actor_id,
                                message_id=self.message_id)
