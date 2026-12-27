# LLM: 唤醒沿原文件发布；稳定键由 store_wake_publication 在原锁内冻结完整配对后安装，查询不补账。
# 模块用途: 保存唤醒、配对观察、宿主认证义务与处理回执；模型正文仍归原投递冻结，不运行模型。
from __future__ import annotations

import copy
import itertools
import json
import math
import os
import stat
import threading
import time
import types
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..common import step_looks
from ..common.cache_freshness import (
    cache_entry_trustworthy,
    cache_stat_signature,
    wal_stat_signature,
)
from ..common.json_io import append_private_jsonl_records
from ..gateway_parts.io import (
    gateway_terminal_cleanup_scope,
    read_json_file,
    read_json_file_report,
    read_json_snapshot,
    update_json_file_atomic,
    write_json_file_atomic,
)
from ..runtime_errors import DataCorruptionError, runtime_error_report
from .models import (
    ConversationThread,
    ObservationEvent,
    WakeSignal,
    new_id,
)
from .store_index import ScanIndex, _OrderedScanSnapshot
from .store_io import (
    now,
    unlink_quietly,
)
from .store_layout import ConversationStorage, wake_urgency
from .store_observations import ObservationStore, observation_from_request
from .store_progress import ProgressStore
from .store_wake_attempts import WakeAttemptStore
from .store_wake_publication import (
    attach_root_migration,
    note_wake_change,
    publication_receipt,
    publish_deduped,
    recover_task_responsibility_index,
    register_task_locator,
    remove_task_locator,
    session_task_identity,
    signal_responsibility_guard,
    task_responsibility_guard,
    task_responsibility_report,
)
from .thread_ready_index import changing, selected_paths

try:
    import fcntl
except ImportError:  # Windows 沿原锁协议保留 sidecar，不尝试即时删除。
    fcntl = None


_KEPT_FILES_MOD = None


def _kept_files():
    global _KEPT_FILES_MOD
    if _KEPT_FILES_MOD is None:
        from ..user_space import kept_files as mod

        _KEPT_FILES_MOD = mod
    return _KEPT_FILES_MOD


# LLM: 一步里问很多次，只看第一眼。看完以后才变的，存下的结论带着旧戳，下一步对不上就重新查，不会漏；本线程自己提交了
#   这个库，提交处会忘掉这一眼（见 kept_files.registered_transaction），同一步里接着就看得到自己写的。
# 函数用途: 不打开库，判断它有没有新的提交：返回一条信息，还没有库是 (None,)；不是普通文件时返回 None，由调用方照常去查库。
def _kept_db_family_stamp(db_path: Path) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
    return step_looks.once(step_looks.database_key(db_path), lambda: _look_at_runtime_log(db_path))


# LLM: 每一笔提交都先写日志文件，所以日志在就只看日志；最后一个连接关掉后日志被收走，内容都在主文件里，才看主文件。
#   日志和主文件都没有就是还没有库。原来三个文件每次都看，一句话要多看近百次。
# 函数用途: 看一眼运行库的日志文件，没有日志看主文件。
def _look_at_runtime_log(db_path: Path) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
    for target in (db_path.with_name(db_path.name + "-wal"), db_path):
        try:
            info = target.lstat()
        except FileNotFoundError:  # absent: the last connection took the log away, or the person has no database yet
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return ((cache_stat_signature if target is db_path else wal_stat_signature)(info),)
    return (None,)


def _kept_stamp_data_same(
    left: tuple[tuple[int, int, int, int, int] | None, ...] | None,
    right: tuple[tuple[int, int, int, int, int] | None, ...] | None,
) -> bool:
    if left is None or right is None or len(left) != len(right):
        return False
    return all(
        (a is None and b is None) or (a is not None and b is not None and a[:4] == b[:4])
        for a, b in zip(left, right)
    )


def _kept_stamp_trustworthy(stamp: tuple[tuple[int, int, int, int, int] | None, ...] | None) -> bool:
    if stamp is None:
        return False
    ago = step_looks.looked_ago_ns()
    return all(entry is None or cache_entry_trustworthy(entry[3] + ago) for entry in stamp)


def _discard_orphan_lock(json_path: Path) -> None:
    """只在原锁上非阻塞取得排他权且记录已消失时，尽力回收普通伴生锁。"""
    if fcntl is None or _kept_files().will_use_kept(json_path):
        return
    lock_path = json_path.with_name(json_path.name + ".lock")
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        opened = os.fstat(descriptor)
        latest = lock_path.lstat()
        # 旧 inode 被另一清扫者移除后，不能误删同名的新锁；非常规文件和多链接也保留。
        if (stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1
                and (opened.st_dev, opened.st_ino) == (latest.st_dev, latest.st_ino)
                and not json_path.exists() and not json_path.is_symlink()):
            os.unlink(lock_path)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# LLM: 显式 refs 优先于观察 refs，沿原有值归一，不推断证据真实性。
# 函数用途: 从已有结构化请求提取唤醒证据引用，不读文件。
def wake_evidence_refs(
    observation: ObservationEvent | None, explicit_refs: object
) -> tuple[str, ...]:
    if explicit_refs is not None:
        refs = explicit_refs
    elif observation is not None:
        refs = observation.evidence_refs
    else:
        refs = ()
    return (
        tuple(str(item) for item in refs if str(item or "").strip())
        if isinstance(refs, (list, tuple))
        else ()
    )


def _discard_orphan_lock_entry(path: Path) -> None:
    """借本轮目录枚举清理旧锁，互斥和身份复核仍归原孤儿锁协议。"""
    if path.name.endswith(".json.lock"):
        json_path = path.with_suffix("")
        if not json_path.exists():
            _discard_orphan_lock(json_path)


# LLM: 信号归属来自已校验线程，观察仅补充原字段；构造不发布或授予执行权。
# 函数用途: 构造待落盘的唤醒信号，保留观察链接、去重键和时间。
def _wake_signal(thread_id: str, current: float, kwargs: dict[str, Any]) -> WakeSignal:
    observation = kwargs.get("observation")
    observation = observation if isinstance(observation, ObservationEvent) else None
    return WakeSignal(
        wake_signal_id=new_id("wake"),
        thread_id=thread_id,
        observation_id=observation.observation_id if observation is not None else "",
        urgency=wake_urgency(kwargs.get("urgency", "urgent")),
        severity=kwargs.get("severity")
        or (observation.severity if observation is not None else ""),
        reason=str(kwargs.get("reason") or "agent_event"),
        source_agent_id=kwargs.get("source_agent_id")
        or (observation.source_agent_id if observation is not None else ""),
        parent_agent_id=kwargs.get("parent_agent_id")
        or (observation.parent_agent_id if observation is not None else ""),
        root_task_id=kwargs.get("root_task_id")
        or (observation.root_task_id if observation is not None else ""),
        summary=kwargs.get("summary") or (observation.summary if observation is not None else ""),
        evidence_refs=wake_evidence_refs(observation, kwargs.get("evidence_refs")),
        created_at=current,
        dedupe_key=str(kwargs.get("dedupe_key") or ""),
        metadata=kwargs.get("metadata") or {},
    )


# LLM: 仅选择现有紧急和普通队列，排序与扫描范围沿原开关。
# 函数用途: 为待处理扫描提供队列次序。
def _wake_kinds(include_normal: bool) -> tuple[str, ...]:
    return ("urgent", "normal") if include_normal else ("urgent",)


# LLM: 解析与建模拆成两步,唯一目的是让读取侧增量索引能缓存"磁盘原始负载"而仍然复用
# 同一份错误口径(runtime_error_report + context + path,逐字与旧实现相同,不含 traceback,
# 因此错误字典对同一份字节是确定性的、可缓存)。任何一步失败都返回同一种结构化错误。
# 函数用途: 读取并解析一条唤醒信号文件,返回磁盘原始负载或结构化错误。
def _read_wake_signal_payload(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        kept = _kept_files()
        raw_text = (
            kept.read(path).decode("utf-8")
            if kept.active_ref(path) is not None
            else path.read_text(encoding="utf-8")
        )
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise ValueError(f"wake signal file is {type(payload).__name__}, expected object")
        return payload, None
    except Exception as exc:
        report = runtime_error_report(exc, context="conversation.wake_signal.read")
        report["path"] = str(path)
        return None, report


# 唤醒信号模型进程内缓存的最大条目数。
_WAKE_SIGNAL_MODEL_CACHE_MAX_ENTRIES_COUNT = 8192
_WAKE_SIGNAL_MODEL_CACHE_LOCK = threading.Lock()
_WAKE_SIGNAL_MODEL_CACHE: OrderedDict[str, tuple[dict[str, Any], WakeSignal]] = OrderedDict()
# 唤醒记录对象进程内缓存的最大条目数。
_WAKE_OBJ_CACHE_MAX_ENTRIES_COUNT = 512
# 进程内按目录记录唤醒、观察与进度策略规划修订号的最大常驻目录数。
# measured: 12-23 单机常驻活跃用户按 5,000 户计，8,192 个目录槽位覆盖全部加载用户且内存不足 1 MB。
_PLANNING_DIR_REVISIONS_MAX_DIRS = 8192
_PLANNING_DIR_REVISIONS_LOCK = threading.Lock()
_PLANNING_DIR_REVISIONS: OrderedDict[Path, int] = OrderedDict()
_PLANNING_DIR_REVISION_NUMBERS = itertools.count(1)


def bump_planning_dir_revision(directory: Path) -> int:
    with _PLANNING_DIR_REVISIONS_LOCK:
        revision = next(_PLANNING_DIR_REVISION_NUMBERS)
        _PLANNING_DIR_REVISIONS[directory] = revision
        _PLANNING_DIR_REVISIONS.move_to_end(directory)
        while len(_PLANNING_DIR_REVISIONS) > _PLANNING_DIR_REVISIONS_MAX_DIRS:
            _PLANNING_DIR_REVISIONS.popitem(last=False)
        return revision


def planning_dir_revision(directory: Path) -> int:
    with _PLANNING_DIR_REVISIONS_LOCK:
        return _PLANNING_DIR_REVISIONS.get(directory, 0)


def forget_planning_dir_revision(directory: Path) -> None:
    with _PLANNING_DIR_REVISIONS_LOCK:
        _PLANNING_DIR_REVISIONS.pop(directory, None)


def install_observation_planner_notifier(observations: object) -> None:
    if not isinstance(observations, ObservationStore):
        return
    if observations.__dict__.get("_planner_append_hooked"):
        return
    original_append = observations.append
    obs_dir = observations.storage.observations_dir

    def _notifying_append(request: dict, *, max_bytes: int | None = None):
        try:
            if max_bytes is None:
                return original_append(request)
            return original_append(request, max_bytes=max_bytes)
        finally:
            bump_planning_dir_revision(obs_dir)

    observations.__dict__["_planner_append_hooked"] = True
    observations.__dict__["append"] = _notifying_append


def install_progress_planner_notifier(progress: object) -> None:
    if not isinstance(progress, ProgressStore):
        return
    if progress.__dict__.get("_planner_write_hooked"):
        return
    original_write = progress._write_policy
    policies_dir = progress.storage.policies_dir

    def _notifying_write_policy(policy):
        try:
            return original_write(policy)
        finally:
            bump_planning_dir_revision(policies_dir)

    progress.__dict__["_planner_write_hooked"] = True
    progress.__dict__["_write_policy"] = _notifying_write_policy


# LLM: WakeSignal 的 metadata 为可变字典；缓存保存与返回边界必须克隆该字典，防止调用方原地修改污染增量索引或模型缓存。
# 函数用途: 克隆缓存中的 WakeSignal 对象，隔离 metadata 可变字典。
def _clone_cached_wake_signal(signal: WakeSignal) -> WakeSignal:
    return replace(
        signal,
        metadata=copy.deepcopy(signal.metadata) if signal.metadata else {},
    )


# LLM: 建模失败与解析失败共用同一 context/path 口径,消费方(guidance/运行时)以 load_error
# 是否存在作硬门,因此这里绝不能吞掉任何一条失败事实。当增量索引返回同一份未变 payload
# 字典对象时直接复用已建模的冻结 WakeSignal,避免大队列每轮重复调用 WakeSignal.from_dict。
# 函数用途: 把一条已解析的唤醒信号负载建模成 WakeSignal,失败时给出同口径错误报告。
def _wake_signal_from_payload(
    path: Path, payload: dict[str, Any]
) -> tuple[WakeSignal | None, dict[str, Any] | None]:
    key = str(path)
    with _WAKE_SIGNAL_MODEL_CACHE_LOCK:
        cached = _WAKE_SIGNAL_MODEL_CACHE.get(key)
        if cached is not None and cached[0] is payload:
            _WAKE_SIGNAL_MODEL_CACHE.move_to_end(key)
            cached_signal = cached[1]
    if cached is not None and cached[0] is payload:
        return _clone_cached_wake_signal(cached_signal), None
    try:
        signal = _clone_cached_wake_signal(WakeSignal.from_dict(payload))
        snapshot = _clone_cached_wake_signal(signal)
        with _WAKE_SIGNAL_MODEL_CACHE_LOCK:
            _WAKE_SIGNAL_MODEL_CACHE[key] = (payload, snapshot)
            _WAKE_SIGNAL_MODEL_CACHE.move_to_end(key)
            while len(_WAKE_SIGNAL_MODEL_CACHE) > _WAKE_SIGNAL_MODEL_CACHE_MAX_ENTRIES_COUNT:
                _WAKE_SIGNAL_MODEL_CACHE.popitem(last=False)
        return signal, None
    except Exception as exc:
        report = runtime_error_report(exc, context="conversation.wake_signal.read")
        report["path"] = key
        return None, report


# LLM: 必须在原ScanIndex.read之后按强引用payload身份命中，错误沿原转换器逐次报告；与既有全局模型缓存不共享返回字典。
# 函数用途: 跳过热队列重复转换器调用，返回独立唤醒快照。
def _memo_wake_signal(store, path, payload, *, cacheable):
    key = str(path)
    with store._wake_obj_cache_lock:
        cached = store._wake_obj_cache.get(key) if cacheable else None
        signal = cached[1] if cached is not None and cached[0] is payload else None
        if signal is not None:
            store._wake_obj_cache.move_to_end(key)
    if signal is not None:
        return _clone_cached_wake_signal(signal), None
    signal, error = _wake_signal_from_payload(path, payload)
    if cacheable and signal is not None and error is None:
        with store._wake_obj_cache_lock:
            store._wake_obj_cache[key] = (payload, signal)
            store._wake_obj_cache.move_to_end(key)
            while len(store._wake_obj_cache) > _WAKE_OBJ_CACHE_MAX_ENTRIES_COUNT:
                store._wake_obj_cache.popitem(last=False)
    return (_clone_cached_wake_signal(signal) if signal is not None else None), error


# LLM: 该读取器只解析不改语义:负载就是磁盘字节的 json.loads 结果,错误就是旧
# _read_wake_signal 的同一份结构化报告,因此增量索引缓存的正是权威读取事实。
# 函数用途: 增量索引与全量扫描共用的读取器,统一 (ok, 负载, 错误) 形状;解析失败时 ok=False。
def _read_wake_signal_entry(
    path: Path,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    payload, error = _read_wake_signal_payload(path)
    # 列目录之后名字已不在 = 那条唤醒刚被自己的一轮结案移走,不是"读不出来":同一个人另一个窗口恰在此时
    # 核对收件箱,把它记成错误就会把写好的子代理报告当成"还有未读"压下,而且不再补发。
    if error is not None:
        kept = _kept_files()
        still_present = (
            kept.exists(path)
            if kept.active_ref(path) is not None
            else os.path.lexists(path)
        )
        if not still_present:
            return False, None, None
    return payload is not None, payload, error


def _wake_order_projection(payload: Any) -> tuple[str, str, tuple[int, float]]:
    """按 WakeSignal.from_dict 同一口径提取待处理状态、所属会话与 (优先级, 创建时间) 排序键。"""
    if not isinstance(payload, dict):
        return "error", "", (0, 0.0)
    try:
        created_at = float(payload.get("created_at") or 0.0)
        float(payload.get("handled_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return "error", "", (0, 0.0)
    if math.isnan(created_at):
        return "error", "", (0, 0.0)
    if str(payload.get("status") or "pending") != "pending":
        return "inactive", "", (0, 0.0)
    urgency = str(payload.get("urgency") or "urgent")
    thread_id = str(payload.get("thread_id") or "")
    return "active", thread_id, (0 if urgency == "urgent" else 1, created_at)


# LLM: 显式复用 storage 与线程/观察回调；发布、去重、冻结及确认顺序必须联测。
# 类用途: 保存唤醒和处理回执，准确原任务的认证义务与投递冻结同沿此账，不新建通知队列。
class WakePlanningCursor:
    """按原待处理目录续读；每页只打开已枚举的 canonical 信号。"""

    def __init__(self, store):
        self.store = store
        self._kinds = iter(("urgent", "normal"))
        self._kind = next(self._kinds)
        self._position: dict = {}
        self._remaining: list[str] = []
        self.done = False
        self.had_read_error = False

    def close(self) -> None:
        self._remaining.clear()
        self.done = True

    def page(self, *, limit: int, deadline: float) -> list[WakeSignal]:
        from ..user_space.directory_paging import directory_page

        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError("wake planning requires a page size in [1, 16]")
        signals = []
        root = self.store.storage.root
        for _ in range(2):
            if self.done or time.monotonic() >= deadline:
                break
            parts = (*self.store.storage.wake_queue_dir.relative_to(root).parts, self._kind)
            directory = root.joinpath(*parts)
            kept = _kept_files()
            if not self._remaining:
                if kept.active_dir(directory) is not None:
                    names, after, self._complete_kind = kept.listing_page(
                        directory, "*.json", after=self._position.get("after", ""), limit=limit - len(signals),
                    )
                    self._position = {"after": after}
                else:
                    names, self._position, self._complete_kind = directory_page(
                        root, parts, self._position, 16, require_dir_fd=False,
                    )
                self._remaining = [name for name in reversed(names) if name.endswith(".json")]
            while self._remaining and len(signals) < limit and time.monotonic() < deadline:
                name = self._remaining.pop()
                path = root.joinpath(*parts, name)
                report = read_json_snapshot(path, context="conversation.wake_signal.plan", trusted_root=root)
                if report.load_error or not report.payload:
                    self.had_read_error = True
                    continue
                signal, error = _wake_signal_from_payload(path, report.payload)
                if error is not None or signal is None:
                    self.had_read_error = True
                    continue
                if signal.status == "pending" and signal.wake_signal_id == name[:-5]:
                    signals.append(signal)
            if self._remaining or not self._complete_kind:
                break
            self._kind = next(self._kinds, None)
            self._position = {}
            self.done = self._kind is None
            if len(signals) >= limit:
                break
        return signals



class WakeStore:
    # LLM: 原回调/发布顺序及attempts保持；对象memo有界且只读，不授予唤醒或消费权限。
    # 函数用途: 连接原唤醒队列、回调和尝试账，初始化热拍对象记忆。
    def __init__(
        self,
        storage: ConversationStorage,
        *,
        require_thread: Callable[[str], ConversationThread],
        update_thread_atomic: Callable[
            [str, Callable[[ConversationThread], ConversationThread]], ConversationThread
        ],
        mark_observations_handled: Callable[..., None],
    ) -> None:
        self.storage = storage
        attach_root_migration(storage)
        self._require_thread = require_thread
        self._update_thread_atomic = update_thread_atomic
        self._mark_observations_handled = mark_observations_handled
        if isinstance(mark_observations_handled, types.MethodType):
            install_observation_planner_notifier(mark_observations_handled.__self__)
        self._wake_obj_cache_lock = threading.RLock()
        self._wake_obj_cache: OrderedDict[str, tuple[dict[str, Any], WakeSignal]] = OrderedDict()
        self._orphan_lock_swept_dirs: set[Path] = set()
        self._kept_planning_state: tuple[
            tuple[tuple[int, int, int, int, int] | None, ...], int, int
        ] | None = None
        # 毒丸尝试账、结案与重放挂在子对象上；pending 定位与观察结案沿用本类同一实现；
        # 读不出信封时按观察记录上的 wake_signal_id 结观察的回调由 ConversationStore 经 attempts.bind_wake_observation_settler 绑定。
        self.attempts = WakeAttemptStore(
            storage, find_pending_path=self._find_path, mark_observations_handled=mark_observations_handled,
        )

    def planning_revision(self, *, db_stamp: Any = ...) -> int:
        from ..runtime_db.schema import parked_runtime_connection_reuse
        from ..user_space.kept_file_families import resolve_kept_dir_ref

        base = planning_dir_revision(self.storage.wake_queue_dir)
        urgent_dir = self.storage.wake_queue_dir / "urgent"
        dir_ref = resolve_kept_dir_ref(urgent_dir)
        if dir_ref is None:
            return base
        kept = _kept_files()
        db_path = kept.db_path_for_root(dir_ref.root, "user")
        stamp = _kept_db_family_stamp(db_path) if db_stamp is ... else db_stamp
        saved = self._kept_planning_state
        if saved is not None and saved[1] == base and _kept_stamp_data_same(saved[0], stamp):
            return base + saved[2]
        if stamp == (None,) and not kept.is_writable_process():
            return base
        # 刚写完的库还不能跨拍复用。一步内用同一份外部版本和本进程提交代数即可。
        key = (self, base, stamp)
        recent = step_looks.known_record(WakeStore.planning_revision, key)
        if recent is not None and stamp is not None:
            return recent
        directories = (urgent_dir, self.storage.wake_queue_dir / "normal")
        with parked_runtime_connection_reuse():
            tokens = kept.change_tokens(directories)
            # 迁移期间可能只有一边已经入库，另一边仍由目录代数覆盖。
            changes = sum(tokens) if tokens is not None else sum(kept.change_token(path) or 0 for path in directories)
        after = _kept_db_family_stamp(db_path)
        if _kept_stamp_data_same(stamp, after):
            step_looks.remember_record(WakeStore.planning_revision, key, base + changes)
        if _kept_stamp_data_same(stamp, after) and _kept_stamp_trustworthy(after):
            assert after is not None
            self._kept_planning_state = (after, base, changes)
        else:
            self._kept_planning_state = None
        return base + changes

    # LLM: 回执纯读，prepared 不冒充完整交付，坏账显式报错；重试和保留 handled 由发布锁内裁决。
    # 函数用途: 查询某个键的完整发布是否 pending/handled，不迁移或修复任何记录。
    def delivery_receipt(self, thread_id: str, dedupe_key: str) -> str:
        """Return 'pending' | 'handled' | '' for one exact dedupe key."""

        return publication_receipt(self.storage, thread_id, dedupe_key)

    # LLM: 检查与发布共用准确task锁；上下文可安全重入，非阻塞争用在提交前拒绝。
    # 函数用途: 为producer提供同任务责任转换的串行化边界。
    def task_responsibility_guard(self, thread_id, session_task_id, *, blocking=True):
        return task_responsibility_guard(self.storage, thread_id, session_task_id, blocking=blocking)

    # LLM: 纯只读task查询，unknown不可解释成空责任；canonical及原发布记录仍为唯一权威。
    # 函数用途: 返回准确任务的待处理wake/prepared引用及读取错误。
    def task_responsibility_report(self, thread_id, session_task_id):
        return task_responsibility_report(self.storage, thread_id, session_task_id)

    # LLM: 显式可写恢复；complete只查metadata，unknown按原owner/index门串行重建，失败保留queued义务并传播原错误。
    # 函数用途: 在resume/restore/drain取任何task共享门前恢复派生覆盖，不把报告改成写入口。
    def recover_task_responsibility_index(self, *, blocking=True):
        return recover_task_responsibility_index(self.storage, blocking=blocking)

    # LLM: 有键配对先冻结原负载，再安装 wake/观察；部分提交原样报错，不追加随机无链观察。
    #   retain_handled 是显式通用策略；无键调用不承诺重试幂等，线程活动仍原子合并。
    # 函数用途: 可靠发布或恢复同一对观察与唤醒，不把迟到请求内容覆盖到原发布。
    def append_observation(
        self,
        observation_request: dict,
        wake_request: dict,
    ) -> tuple[ObservationEvent, WakeSignal]:
        """Freeze keyed content, then publish the wake before its linked observation."""
        thread_id = str(observation_request.get("thread_id") or "")
        thread = self._require_thread(thread_id)
        wake_thread_id = str(wake_request.get("thread_id") or thread_id)
        if wake_thread_id != thread.thread_id:
            raise ValueError("observation and wake signal must use the same thread")
        observation, _observed_at = observation_from_request(thread.thread_id, observation_request)
        kwargs = {
            "observation": observation,
            "urgency": wake_request.get("urgency", "urgent"),
            "severity": wake_request.get("severity", ""),
            "reason": wake_request.get("reason", "agent_event"),
            "source_agent_id": wake_request.get("source_agent_id", ""),
            "parent_agent_id": wake_request.get("parent_agent_id", ""),
            "root_task_id": wake_request.get("root_task_id", ""),
            "summary": wake_request.get("summary", ""),
            "evidence_refs": wake_request.get("evidence_refs"),
            "dedupe_key": wake_request.get("dedupe_key", ""),
            "metadata": wake_request.get("metadata") or {},
        }
        signal = _wake_signal(thread.thread_id, now(wake_request.get("now")), kwargs)
        obs_db_scope: tuple[Path, str] | None = None
        try:
            if signal.dedupe_key:
                from .observation_index import resolve_conv_db_scope

                obs_db_scope = resolve_conv_db_scope(self.storage.root)
                linked, selected = publish_deduped(
                    self.storage, signal, observation=observation,
                    retain_handled=wake_request.get("retain_handled", False),
                )
                assert linked is not None
            else:
                from .observation_index import (
                    ensure_storage_obs_db_active,
                    insert_observation_in_tx,
                    mark_obs_direct_db_write,
                    note_conv_db_mutation,
                )
                from .store_observations import _in_process_observation_guard

                kept = _kept_files()
                wake_path = self.storage.wake_signal_path(signal)
                ref = kept.active_ref(wake_path)
                obs_db_scope = ensure_storage_obs_db_active(self.storage) if ref is not None else None
                if ref is not None and obs_db_scope is not None:
                    linked_candidate = replace(observation, wake_signal_id=signal.wake_signal_id)
                    obs_path = self.storage.observation_path(thread_id)
                    with (
                        signal_responsibility_guard(self.storage, signal),
                        _in_process_observation_guard(obs_path),
                        kept.transaction(ref.root, scope="user", durable=True) as conn,
                    ):
                        register_task_locator(self.storage, signal)
                        with changing(wake_path):
                            write_json_file_atomic(wake_path, signal.to_dict())
                        linked = insert_observation_in_tx(conn, obs_db_scope[0], obs_db_scope[1], linked_candidate)
                    selected = signal
                    mark_obs_direct_db_write(*obs_db_scope)
                    note_conv_db_mutation(*obs_db_scope)
                    note_wake_change(self.storage)
                else:
                    selected = self._write_new(signal)
                    linked = replace(observation, wake_signal_id=selected.wake_signal_id)
                    # 私有追加：0600/0700，存量宽权限观察账本下次写入即收紧；内容逐字节不变。
                    append_private_jsonl_records(self.storage.observation_path(thread_id), [linked.to_dict()], sort_keys=True)
        finally:
            bump_planning_dir_revision(self.storage.wake_queue_dir)
            bump_planning_dir_revision(self.storage.observations_dir)
            if obs_db_scope is not None:
                from .observation_index import sync_obs_ingested_plan_rev

                sync_obs_ingested_plan_rev(obs_db_scope[0], obs_db_scope[1], self.storage.observations_dir)
        self._update_thread_atomic(
            thread.thread_id,
            lambda latest: replace(latest, updated_at=max(latest.updated_at, linked.observed_at)),
        )
        return linked, selected

    # LLM: 沿原无键发布入口，task定位预留与canonical写在同一责任锁内；不另写观察或投递状态。
    # 函数用途: 发布一条不需要去重领取的新唤醒。
    def _write_new(self, signal: WakeSignal) -> WakeSignal:
        return self._publish_unkeyed(signal)

    # LLM: 无键不承诺幂等，但定位必须先于canonical；原非阻塞队列锁/私有写不变。
    # 函数用途: 将无键唤醒纳入task责任定位，仍发布独立原事件。
    def _publish_unkeyed(self, signal: WakeSignal, *, blocking: bool = True) -> WakeSignal:
        kept = _kept_files()
        try:
            with signal_responsibility_guard(self.storage, signal, blocking=blocking):
                path = self.storage.wake_signal_path(signal)
                ref = kept.active_ref(path)
                if ref is not None:
                    with kept.transaction(ref.root, scope="user", durable=True, wait_ms=None if blocking else 0):
                        register_task_locator(self.storage, signal, blocking=blocking)
                        with changing(path):
                            if not blocking:
                                from ..common.json_io import (
                                    locked_json_path,
                                    write_private_json_file_atomic_no_newline_unlocked,
                                )

                                with locked_json_path(path, blocking=False):
                                    write_private_json_file_atomic_no_newline_unlocked(path, signal.to_dict())
                            else:
                                write_json_file_atomic(path, signal.to_dict())
                else:
                    register_task_locator(self.storage, signal, blocking=blocking)
                    with changing(path):
                        if not blocking:
                            from ..common.json_io import (
                                locked_json_path,
                                write_private_json_file_atomic_no_newline_unlocked,
                            )

                            with locked_json_path(path, blocking=False):
                                write_private_json_file_atomic_no_newline_unlocked(path, signal.to_dict())
                        else:
                            write_json_file_atomic(path, signal.to_dict())
                note_wake_change(self.storage)
                return signal
        finally:
            bump_planning_dir_revision(self.storage.wake_queue_dir)

    # LLM: 稳定键沿原发布锁冻结信号，显式 retain_handled 控制已消费重发；无键仍直接发布。
    # 函数用途: 创建或恢复一个信号，普通 Goal 在上一代处理后仍能正常继续。
    # LLM: blocking默认True保原发布；C只给原锁传False，原去重/信号/paired半提交仍由同一发布账重放。
    # 函数用途: 原唤醒可选择锁忙立即报错，不跳过信号或伪称发布完成。
    def raise_signal(self, request: dict, *, blocking: bool = True) -> WakeSignal:
        thread_id = str(request.get("thread_id") or "")
        thread = self._require_thread(thread_id)
        kwargs = {
            "observation": request.get("observation"),
            "urgency": request.get("urgency", "urgent"),
            "severity": request.get("severity", ""),
            "reason": request.get("reason", "agent_event"),
            "source_agent_id": request.get("source_agent_id", ""),
            "parent_agent_id": request.get("parent_agent_id", ""),
            "root_task_id": request.get("root_task_id", ""),
            "summary": request.get("summary", ""),
            "evidence_refs": request.get("evidence_refs"),
            "dedupe_key": request.get("dedupe_key", ""),
            "metadata": request.get("metadata") or {},
        }
        signal = _wake_signal(thread.thread_id, now(request.get("now")), kwargs)
        if signal.dedupe_key:
            try:
                return publish_deduped(
                    self.storage, signal, retain_handled=request.get("retain_handled", False), blocking=blocking,
                    supersedes=str(request.get("supersedes") or ""),
                )[1]
            finally:
                bump_planning_dir_revision(self.storage.wake_queue_dir)
        return self._publish_unkeyed(signal, blocking=blocking)

    # LLM: 保留调用方只取结果的原接口，严格错误处理须调用 pending_report。
    # 函数用途: 读取有界待处理信号，不消费队列。
    def pending(self, *, limit: int = 100, include_normal: bool = True, thread_id: str = "") -> list[WakeSignal]:
        # 调度只取候选；同刻名单等窗口结束再补。权威查缺与退役用 pending_report，不走此规则。
        signals, _load_errors = self._pending_report(limit, include_normal, thread_id, cache_entry_trustworthy)
        return signals

    def planning_pending_cursor(self) -> WakePlanningCursor:
        return WakePlanningCursor(self)

    # LLM: 精确 ID 查询不能受分页 limit 截断，也不能命中已处理记录。
    # 函数用途: 查找一条尚待消费的唤醒。
    def pending_one(self, wake_signal_id: str, *, deadline: float | None = None) -> WakeSignal | None:
        """按原 ID 读取 pending 信封，交接调用沿同一绝对锁期限。"""
        wake_id = str(wake_signal_id or "").strip()
        if deadline is None:
            return self._pending_by_id(wake_id)
        with gateway_terminal_cleanup_scope(deadline=deadline):
            return self._pending_by_id(wake_id, deadline=deadline)

    # LLM: 首次模型投递负载沿原信号锁冻结，后续重投不能覆盖已冻结内容。
    # 函数用途: 在待处理信号上保存可恢复的 owner 投递快照。
    def cache_delivery(
        self,
        wake_signal_id: str,
        delivery: dict[str, Any],
    ) -> WakeSignal | None:
        """Freeze one model-authored owner payload on its existing durable wake."""

        selected_id = str(wake_signal_id or "").strip()
        path = self._find_path(selected_id)
        if path is None:
            return None
        cached: WakeSignal | None = None

        # LLM: 锁内同时核对信号 ID、pending 状态和既有冻结值。
        # 函数用途: 仅为仍匹配的未冻结信号写入模型投递负载。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal cached
            signal = WakeSignal.from_dict(data)
            if signal.wake_signal_id != selected_id or signal.status != "pending":
                return data
            metadata = dict(signal.metadata or {})
            existing = metadata.get("owner_delivery")
            # 外发前存下的那份（投递状态为空）由发送之后带回执的那份接替；其它冻结值不可覆盖。
            if isinstance(existing, dict) and existing.get("last_delivery_status") != "":
                cached = signal
                return data
            metadata["owner_delivery"] = dict(delivery)
            cached = replace(signal, metadata=metadata)
            return cached.to_dict()

        try:
            with changing(path):
                update_json_file_atomic(path, updater, require_existing=True)
        finally:
            bump_planning_dir_revision(self.storage.wake_queue_dir)
        return cached

    # LLM: 仅宿主typed工具结果调用；原pending wake锁内核exact task/thread，首次义务不可覆盖，正文仍归owner_delivery。
    # 函数用途: 给现有唤醒冻结需要用户处理的安全事实，不新建队列，不改变调度或消息身份。
    def freeze_required_user_action(self, wake_signal_id: str, *, thread_id: str, task_id: str, actions: list) -> WakeSignal | None:
        from .required_user_action import normalize_required_action

        selected = [value for item in actions if (value := normalize_required_action(item)) is not None]
        path = self._find_path(wake_signal_id)
        if not selected or path is None:
            return None
        frozen = None

        # LLM: 同一原wake只写一次；来源不匹配或已终结返回无写，不能借错误通知替换收件人。
        # 函数用途: 原子保存同片认证拒绝义务，重启仍读取同一事实。
        def updater(data):
            nonlocal frozen
            signal = WakeSignal.from_dict(data)
            if (signal.wake_signal_id != wake_signal_id or signal.status != 'pending'
                    or signal.thread_id != thread_id or signal.root_task_id != task_id):
                return data
            metadata = dict(signal.metadata or {})
            expected = {'schema': 'wake-required-user-action.v1',
                'thread_id': thread_id, 'task_id': task_id, 'actions': selected}
            if 'required_user_action' in metadata and metadata['required_user_action'] != expected:
                return data
            metadata['required_user_action'] = expected
            frozen = replace(signal, metadata=metadata)
            return frozen.to_dict()

        try:
            with changing(path):
                update_json_file_atomic(path, updater, require_existing=True)
        finally:
            bump_planning_dir_revision(self.storage.wake_queue_dir)
        return frozen

    # LLM: 紧急级别和创建时间排序、limit 及逐条错误必须保持原语义。
    # 函数用途: 合并所选队列的待处理信号与读取错误。
    def pending_report(
        self, *, limit: int = 100, include_normal: bool = True, thread_id: str = ""
    ) -> tuple[list[WakeSignal], list[dict[str, Any]]]:
        return self._pending_report(limit, include_normal, thread_id, None)

    def _pending_report(
        self, limit: int, include_normal: bool, thread_id: str, names_due: Callable[[int], bool] | None,
    ) -> tuple[list[WakeSignal], list[dict[str, Any]]]:
        signals: list[WakeSignal] = []
        load_errors: list[dict[str, Any]] = []
        urgent_selected = 0
        for kind in _wake_kinds(include_normal):
            tier_limits = (
                (limit, max(0, limit - urgent_selected))
                if limit > 0
                else None
            )
            kind_signals, kind_errors = self._pending_kind_report(
                kind, thread_id=thread_id, tier_limits=tier_limits, names_due=names_due,
            )
            if limit > 0 and kind == "urgent":
                urgent_selected = sum(1 for item in kind_signals if item.urgency == "urgent")
            signals.extend(kind_signals)
            load_errors.extend(kind_errors)
        signals.sort(key=lambda item: (0 if item.urgency == "urgent" else 1, item.created_at))
        selected = signals if limit <= 0 else signals[:limit]
        return selected, load_errors

    # LLM: task锁先于canonical写；先handled再移pending，之后才清定位；观察确认仍在原结案之后。
    # 函数用途: 持久确认一条唤醒已处理，并更新关联观察回执。
    def mark_handled(self, wake_signal_id: str, *, now: float | None = None) -> WakeSignal | None:
        path = self._find_path(wake_signal_id)
        if path is None or not (data := read_json_file(path)):
            return None
        original = WakeSignal.from_dict(data)
        kept = _kept_files()
        try:
            with signal_responsibility_guard(self.storage, original):
                path = self._find_path(wake_signal_id)
                if path is None:
                    return None
                ref = kept.active_ref(path)
                if ref is not None:
                    with kept.transaction(ref.root, scope="user", durable=True):
                        try:
                            raw = kept.read(path)
                        except FileNotFoundError:  # absent: another worker concurrently consumed this wake row
                            return None
                        selected = WakeSignal.from_dict(json.loads(raw))
                        if session_task_identity(selected) != session_task_identity(original):
                            raise DataCorruptionError("wake task identity changed while settling")
                        current = now if now is not None else time.time()
                        handled = replace(selected, status="handled", handled_at=current)
                        handled_bytes = json.dumps(
                            handled.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        ).encode("utf-8")
                        kept.write(
                            self.storage.wake_handled_dir / f"{handled.wake_signal_id}.json",
                            handled_bytes,
                        )
                        with changing(path):
                            kept.remove(path, missing_ok=False)
                    remove_task_locator(self.storage, handled)
                else:
                    if not (data := read_json_file(path)):
                        return None
                    selected = WakeSignal.from_dict(data)
                    if session_task_identity(selected) != session_task_identity(original):
                        raise DataCorruptionError("wake task identity changed while settling")
                    current = now if now is not None else time.time()
                    handled = replace(selected, status="handled", handled_at=current)
                    write_json_file_atomic(
                        self.storage.wake_handled_dir / f"{handled.wake_signal_id}.json", handled.to_dict()
                    )
                    with changing(path):
                        unlink_quietly(path)
                        _discard_orphan_lock(path)
                    remove_task_locator(self.storage, handled)
            note_wake_change(self.storage)
            if handled.observation_id:
                self._mark_observations_handled([handled.observation_id], now=handled.handled_at)
            return handled
        finally:
            bump_planning_dir_revision(self.storage.wake_queue_dir)
            bump_planning_dir_revision(self.storage.observations_dir)

    # LLM: 只在两个原队列查找精确文件名，不访问归档或使用文本匹配。
    # 函数用途: 定位一个待处理唤醒的现存路径。
    def _find_path(self, wake_signal_id: str) -> Path | None:
        name = f"{wake_signal_id}.json"
        kept = _kept_files()
        for kind in ("urgent", "normal"):
            path = self.storage.wake_queue_dir / kind / name
            if kept.active_ref(path) is not None:
                if kept.exists(path):
                    return path
            elif path.exists():
                return path
        return None

    # LLM: 原索引调用/metrics和load_error硬门不变；对象memo仅省成功负载转换，异常仍沿原转换器。
    # 函数用途: 读取原队列pending信号和错误，热拍复用独立模型快照。
    def _pending_kind_report(
        self,
        kind: str,
        *,
        thread_id: str = "",
        tier_limits: tuple[int, int] | None = None,
        names_due: Callable[[int], bool] | None,
    ) -> tuple[list[WakeSignal], list[dict[str, Any]]]:
        directory = self.storage.wake_queue_dir / kind
        index = self.storage.indexes.get(f"wake:{kind}")
        # 旧锁只在本实例首次查询该目录时清扫；后续结案即时回收，热拍不重复扫描历史。
        with self._wake_obj_cache_lock:
            sweep = directory not in self._orphan_lock_swept_dirs
            self._orphan_lock_swept_dirs.add(directory)
        observer = _discard_orphan_lock_entry if sweep else None
        scan_snapshot: _OrderedScanSnapshot | None = None
        listing_errors = []

        def read_directory(path, pattern):
            # 813：真实 EIO 时 Path.glob 会给四条已落盘提醒返回零条零错；原回退枚举需保留 OSError。
            try:
                return sorted(entry for entry in path.iterdir() if entry.match(pattern))
            except OSError as exc:
                listing_errors.append({**runtime_error_report(exc, context="conversation.wake_queue.read"),
                                       "path": str(path), "errno": exc.errno})
                return []

        if thread_id and _kept_files().active_dir(directory) is None:
            paths, use_index = selected_paths(
                self.storage.indexes, index, directory, thread_id, _read_wake_signal_entry,
                "wake_signal_id", on_entry=observer, unreadable=read_directory, names_due=names_due,
            )
        else:
            paths = index.ordered_paths(directory, "*.json", on_entry=observer, unreadable=read_directory)
            use_index, scan_snapshot = self.storage.indexes.usable_snapshot(
                index, key=f"wake:{kind}", directory=directory, pattern="*.json",
            )
        if listing_errors:
            return [], listing_errors
        if use_index and tier_limits is not None:
            return self._pending_kind_ordered(
                index,
                directory,
                paths,
                thread_id=thread_id,
                tier_limits=tier_limits,
                scan_snapshot=scan_snapshot,
            )
        return self._pending_kind_full_scan(
            index,
            paths,
            thread_id=thread_id,
            use_index=use_index,
        )

    def _pending_kind_full_scan(
        self,
        index: ScanIndex,
        paths: list[Path],
        *,
        thread_id: str,
        use_index: bool,
        raw_reads: dict[str, tuple[bool, dict[str, Any] | None, dict[str, Any] | None]] | None = None,
    ) -> tuple[list[WakeSignal], list[dict[str, Any]]]:
        signals: list[WakeSignal] = []
        load_errors: list[dict[str, Any]] = []
        for path in paths:
            cached_raw = raw_reads.get(path.name) if raw_reads is not None else None
            if cached_raw is not None:
                ok, payload, error = cached_raw
            else:
                ok, payload, error = self.storage.indexes.read(
                    index,
                    path,
                    _read_wake_signal_entry,
                    identity_key="wake_signal_id",
                    use_index=use_index,
                )
            if error is not None:
                load_errors.append(error)
            if payload is None:
                continue
            signal, signal_error = _memo_wake_signal(
                self, path, payload, cacheable=ok and use_index,
            )
            if signal_error is not None:
                if ok and use_index:
                    index.mark_ordered_error(path.name)
                load_errors.append(signal_error)
                continue
            if (
                signal is not None
                and signal.status == "pending"
                and (not thread_id or signal.thread_id == thread_id)
            ):
                signals.append(signal)
        return signals, load_errors

    def _read_wake_candidate(
        self,
        index: ScanIndex,
        path: Path,
        *,
        raw_reads: dict[str, tuple[bool, dict[str, Any] | None, dict[str, Any] | None]],
    ) -> tuple[WakeSignal | None, dict[str, Any] | None]:
        cached_raw = raw_reads.get(path.name)
        if cached_raw is not None:
            ok, payload, error = cached_raw
        else:
            ok, payload, error = self.storage.indexes.read(
                index,
                path,
                _read_wake_signal_entry,
                identity_key="wake_signal_id",
                use_index=True,
            )
        if error is not None or payload is None:
            return None, error
        signal, signal_error = _memo_wake_signal(self, path, payload, cacheable=ok)
        if signal_error is not None:
            index.mark_ordered_error(path.name)
            return None, signal_error
        return signal, None

    def _pending_kind_ordered(
        self,
        index: ScanIndex,
        directory: Path,
        paths: list[Path],
        *,
        thread_id: str,
        tier_limits: tuple[int, int],
        scan_snapshot: _OrderedScanSnapshot | None = None,
    ) -> tuple[list[WakeSignal], list[dict[str, Any]]]:
        allowed = {path.name for path in paths} if thread_id else None
        to_verify, scan_token, steady = index.prepare_ordered_scan(
            paths,
            _wake_order_projection,
            directory=directory,
            full_directory=not thread_id,
            snapshot=scan_snapshot,
        )
        if to_verify is None:
            return self._pending_kind_full_scan(
                index,
                paths,
                thread_id=thread_id,
                use_index=False,
            )
        raw_reads: dict[str, tuple[bool, dict[str, Any] | None, dict[str, Any] | None]] = {}
        verified: dict[str, tuple[WakeSignal | None, dict[str, Any] | None]] = {}
        uncached_names: set[str] = set()
        for path in to_verify:
            ok, payload, error = self.storage.indexes.read(
                index,
                path,
                _read_wake_signal_entry,
                identity_key="wake_signal_id",
                use_index=True,
            )
            raw_reads[path.name] = (ok, payload, error)
            if not index.is_ordered_scan_intact(scan_token):
                return self._pending_kind_full_scan(
                    index,
                    paths,
                    thread_id=thread_id,
                    use_index=False,
                    raw_reads=raw_reads,
                )
            if not ok or payload is None or not index.has_entry(path.name):
                uncached_names.add(path.name)
                verified[path.name] = self._read_wake_candidate(
                    index, path, raw_reads=raw_reads,
                )
        if not thread_id and not steady:
            if not index.note_ordered_scan_complete(
                directory, uncached_names, scan_token, snapshot=scan_snapshot
            ):
                return self._pending_kind_full_scan(
                    index,
                    paths,
                    thread_id=thread_id,
                    use_index=False,
                    raw_reads=raw_reads,
                )

        for name in index.ordered_error_names():
            if allowed is not None and name not in allowed:
                continue
            if name not in verified:
                verified[name] = self._read_wake_candidate(
                    index, directory / name, raw_reads=raw_reads,
                )

        checked_pairs: set[tuple[tuple[int, Any], str]] = set()
        while True:
            candidates = index.select_ordered_candidates(
                scope=thread_id,
                tier_limits=tier_limits,
                allowed=allowed,
            )
            if not candidates:
                break
            stale = False
            for expected_key, name in candidates:
                if name in verified:
                    signal, error = verified[name]
                else:
                    signal, error = self._read_wake_candidate(
                        index, directory / name, raw_reads=raw_reads,
                    )
                    verified[name] = (signal, error)
                pair = (expected_key, name)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                if (
                    error is not None
                    or signal is None
                    or signal.status != "pending"
                    or (thread_id and signal.thread_id != thread_id)
                    or (0 if signal.urgency == "urgent" else 1, signal.created_at) != expected_key
                ):
                    stale = True
            if not stale:
                break

        if not index.is_ordered_scan_intact(scan_token):
            return self._pending_kind_full_scan(
                index,
                paths,
                thread_id=thread_id,
                use_index=False,
                raw_reads=raw_reads,
            )

        signals: list[WakeSignal] = []
        load_errors: list[dict[str, Any]] = []
        for _name, (signal, error) in sorted(verified.items()):
            if error is not None:
                load_errors.append(error)
            elif (
                signal is not None
                and signal.status == "pending"
                and (not thread_id or signal.thread_id == thread_id)
            ):
                signals.append(signal)
        return signals, load_errors

    # LLM: 精确路径只接受 pending 状态，已处理信号不重新激活。
    # 函数用途: 按 ID 读回待处理唤醒对象。
    def _pending_by_id(self, wake_signal_id: str, *, deadline: float | None = None) -> WakeSignal | None:
        path = self._find_path(wake_signal_id)
        if path is None:
            return None
        if deadline is None:
            data = read_json_file(path)
        else:
            report = read_json_file_report(path, deadline=deadline, context="conversation.wake.restart")
            if report.load_error:
                if report.source_error is not None:
                    raise report.source_error
                raise DataCorruptionError("待交接唤醒无法解析为 JSON 对象")
            data = report.payload
        signal = WakeSignal.from_dict(data) if data else None
        return signal if signal is not None and signal.status == "pending" else None
