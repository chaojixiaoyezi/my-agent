# 进度策略的到期选择由调度器负责，归档由账本维护负责。
from __future__ import annotations

import copy
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..gateway_parts.io import write_json_file_atomic
from ..runtime_errors import runtime_error_report
from .background_team_lifecycle import BACKGROUND_IDENTITY_KEY
from .models import (
    ConversationThread,
    ProgressPolicy,
    new_id,
)
from .store_io import now
from .store_layout import ConversationStorage

# 无进展退避封顶倍数:间隔最多拉长到 8×(streak≥3 封顶),够让卡死任务把资源让给活任务,
# 又不至于把守望任务拖到没响应;有进展即归零复原,永不 disable。
_NO_PROGRESS_MAX_BACKOFF_MULTIPLIER = 8

# 这里只持久化调度层判定后的普通执行失败；供应/配置错误不计入策略退休。
# 调度层传入按 policy_id 确定的退避，连续失败达阈值后停用；成功报告清零。
# 退休策略不再参与 due 扫描，原失败事实仍保留在 metadata，供应冷却另由进程内组件管理。
_POLICY_FAILURE_RETIRE_AFTER_COUNT = 3
# 进度汇报策略对象进程内缓存的最大条目数。
_POLICY_OBJ_CACHE_MAX_ENTRIES_COUNT = 512


# LLM: 在原ScanIndex.read之后按负载对象身份记忆，错误不记忆；非空metadata深复制，空值每次创建独立字典。
# 函数用途: 复用有效进度策略对象，省去空metadata深复制，不改变统计、错误报告或副本隔离。
def _memo_progress_policy(store, path, payload, *, cacheable):
    key = str(path)
    with store._policy_obj_cache_lock:
        cached = store._policy_obj_cache.get(key) if cacheable else None
        policy = cached[1] if cached is not None and cached[0] is payload else None
        if policy is not None:
            store._policy_obj_cache.move_to_end(key)
    if policy is not None:
        return replace(policy, metadata=copy.deepcopy(policy.metadata) if policy.metadata else {}), None
    policy, error = _progress_policy_from_payload(path, payload)
    if cacheable and policy is not None and error is None:
        snapshot = replace(policy, metadata=copy.deepcopy(policy.metadata) if policy.metadata else {})
        with store._policy_obj_cache_lock:
            store._policy_obj_cache[key] = (payload, snapshot)
            store._policy_obj_cache.move_to_end(key)
            while len(store._policy_obj_cache) > _POLICY_OBJ_CACHE_MAX_ENTRIES_COUNT:
                store._policy_obj_cache.popitem(last=False)
    return (replace(policy, metadata=copy.deepcopy(policy.metadata) if policy.metadata else {}) if policy is not None else None), error


# LLM: 策略解析和建模错误必须保持同一 context、path、policy_id 口径。
# 函数用途: 构造有定位信息的进度策略读失败报告。
def _progress_policy_read_error(path: Path, exc: BaseException) -> dict[str, Any]:
    report = runtime_error_report(exc, context="conversation.progress_policy.read")
    report["path"] = str(path)
    report["policy_id"] = path.stem
    return report


# LLM: 解析与建模拆两步,唯一目的是让读取侧增量索引缓存"磁盘原始负载"而仍复用同一份
# 错误口径(与旧 _read_progress_policy_report 逐字相同的报告:context + path + policy_id,
# 不含 traceback,因此对同一份字节确定性可缓存)。
# 函数用途: 读取并解析一个进度策略文件,返回磁盘原始负载或结构化错误。
def _read_progress_policy_payload(
    path: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"progress policy is {type(data).__name__}, expected object")
        return data, None
    except (OSError, UnicodeError, ValueError) as exc:
        return None, _progress_policy_read_error(path, exc)


# LLM: 建模失败与解析失败共用 _progress_policy_read_error,保证 load_error 集合逐条不变。
# 函数用途: 把一份已解析的策略负载建模成 ProgressPolicy,失败时给出同口径错误报告。
def _progress_policy_from_payload(
    path: Path, payload: dict[str, Any]
) -> tuple[ProgressPolicy | None, dict[str, Any] | None]:
    try:
        return ProgressPolicy.from_dict(payload), None
    except (OSError, UnicodeError, ValueError) as exc:
        return None, _progress_policy_read_error(path, exc)


# LLM: 旧实现的 try 块只覆盖"解析 + 建模"两步,拆开后两步的异常类型与错误报告完全一致,
# 因此 load_error 的 category/error_type/message/context/path/policy_id 逐字不变。
# 函数用途: 读取一个进度策略文件并建模,失败时返回同口径结构化错误。
def _read_progress_policy_report(path: Path) -> tuple[ProgressPolicy | None, dict[str, Any] | None]:
    payload, error = _read_progress_policy_payload(path)
    if payload is None:
        return None, error
    return _progress_policy_from_payload(path, payload)


# LLM: 增量索引与全量扫描共用同一读取器;解析失败时 ok=False,调用方按原语义把它计入
# load_errors,因此索引不会让任何一条策略读取失败被静默跳过。
# 函数用途: 进度策略文件的索引读取器,统一 (ok, 负载, 错误) 形状。
def _read_progress_policy_entry(
    path: Path,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    payload, error = _read_progress_policy_payload(path)
    return payload is not None, payload, error


@contextmanager
def background_publication_admission(store, thread, *, blocking: bool = True):
    """与身份退役串行提交新的续作责任；普通线程沿原路径。"""
    if BACKGROUND_IDENTITY_KEY not in (getattr(thread, "metadata", None) or {}):
        yield
        return

    from ..concurrency.lock_order import held_locks
    from .background_team_lifecycle import (
        background_identity,
        background_identity_admission_held,
        background_identity_transition,
    )
    from .business_access import BusinessError

    thread_id = thread.thread_id
    guard = nullcontext()
    if not background_identity_admission_held(store, thread_id):
        # 收口有时已持 task 事务；只尝试准入，防止与准入→task 的派发形成等待环。
        guard = background_identity_transition(store, thread_id, blocking=blocking and not held_locks())
    with guard:
        latest = store._require_thread(thread_id)
        identity = background_identity(latest)
        if latest.owner_id != thread.owner_id or identity is None or identity.identity_state == "retired":
            raise BusinessError("AGENT_NOT_AVAILABLE", effect_outcome="not_started",
                                details={"identity_state": identity.identity_state if identity is not None else "unknown"})
        yield


# LLM: 依赖仅为同源目录和线程校验；策略状态不能由模型文案或索引裁决。
# 类用途: 保存进度策略、投影到期队列并执行原更新和归档操作。
class ProgressStore:
    # LLM: 原存储/线程校验保持；有界对象memo只省建模，不记录调度或执行权。
    # 函数用途: 初始化策略存取能力及线程安全的只读对象记忆。
    def __init__(
        self, storage: ConversationStorage, *, require_thread: Callable[[str], ConversationThread]
    ) -> None:
        self.storage = storage
        self._require_thread = require_thread
        self._policy_obj_cache_lock = threading.RLock()
        self._policy_obj_cache: OrderedDict[str, tuple[dict[str, Any], ProgressPolicy]] = OrderedDict()

    # LLM: 仍创建新的 policy ID，先验证线程后写入原路径，不暗中改成覆盖式 upsert。
    # 函数用途: 为现有线程保存一条新的进度策略。
    def create(self, request: dict) -> ProgressPolicy:
        thread_id = str(request.get("thread_id") or "")
        thread = self._require_thread(thread_id)
        current = now(request.get("now"))
        interval_seconds = max(0, int(request.get("interval_seconds") or 0))
        policy = ProgressPolicy(
            policy_id=new_id("policy"),
            thread_id=thread_id,
            task_id=str(request.get("task_id") or ""),
            interval_seconds=interval_seconds,
            next_due_at=current + interval_seconds,
            route_channel=str(request.get("route_channel") or "internal"),
            route_target=str(request.get("route_target") or ""),
            metadata=request.get("metadata") or {},
        )
        with background_publication_admission(self, thread):
            self._write_policy(policy)
        return policy

    def _write_policy(self, policy: ProgressPolicy) -> None:
        write_json_file_atomic(self.storage.policy_path(policy.policy_id), policy.to_dict())
        from ..local_storage.owner_read_index import note_pending_projection_dirty

        note_pending_projection_dirty(self.storage.root, "schedule")

    # LLM: 坏账保持原只返回对象的入口语义，需严格诊断时使用列表报告。
    # 函数用途: 按精确 ID 读取进度策略。
    def load(self, policy_id: str) -> ProgressPolicy | None:
        policy, _ = _read_progress_policy_report(self.storage.policy_path(policy_id))
        return policy

    # LLM: 仅包装原列表报告，不更新 due 或处理状态。
    # 函数用途: 按原 enabled 开关列出策略对象。
    def list(self, *, enabled_only: bool = False) -> list[ProgressPolicy]:
        policies, _ = self.list_report(enabled_only=enabled_only)
        return policies

    # LLM: 原目录/usable/read调用不变以保留全部metrics；仅有效索引负载复用对象，过滤/排序和坏账继续原口径。
    # 函数用途: 列出独立策略对象及逐条错误，跳过未变负载的重复建模。
    def list_report(
        self, *, enabled_only: bool = False
    ) -> tuple[list[ProgressPolicy], list[dict[str, Any]]]:
        policies: list[ProgressPolicy] = []
        load_errors: list[dict[str, Any]] = []
        index = self.storage.indexes.get("progress_policies")
        paths = index.ordered_paths(self.storage.policies_dir, "*.json")
        use_index = self.storage.indexes.usable(
            index, key="progress_policies", directory=self.storage.policies_dir, pattern="*.json"
        )
        for path in paths:
            _ok, payload, error = self.storage.indexes.read(
                index,
                path,
                _read_progress_policy_entry,
                identity_key="policy_id",
                use_index=use_index,
            )
            policy: ProgressPolicy | None = None
            if payload is not None:
                # 负载与解析错误互斥,因此这里换成"建模阶段"的同口径错误,一个文件仍只贡献一条错误。
                policy, error = _memo_progress_policy(self, path, payload, cacheable=_ok and use_index)
            if policy is not None:
                policies.append(policy)
            if error is not None:
                load_errors.append(error)
        policies = [policy for policy in policies if policy.enabled] if enabled_only else policies
        policies.sort(key=lambda item: item.next_due_at)
        return policies, load_errors

    # LLM: 仅使用结构化无进展次数与元数据顺延，保留原间隔和退避上限。
    # 函数用途: 保存一次已汇报进度的时间及后续到期位置。
    def mark_reported(
        self,
        policy_id: str,
        *,
        now: float | None = None,
        no_progress_streak: int | None = None,
        metadata_updates: dict[str, Any] | None = None,
    ) -> ProgressPolicy:
        # no_progress_streak(§6-B4 退避):调度器在唤醒轮结束后按【结构化信号】(本轮工具调用
        # 全失败或压根没调工具=无进展)传入连续无进展轮数;间隔按 2^streak 拉长、封顶 8 倍——
        # 卡死任务自动让出资源但【永不停机】(区别于 disable 退休),一有进展 streak 归零复原。
        # None = 旧语义原样(按原 interval 顺延,不碰 streak 账目),供续命/去重等非执行路径用。
        policy = self.load(policy_id)
        if policy is None:
            raise KeyError(f"unknown progress policy: {policy_id}")
        current = now if now is not None else time.time()
        interval = max(0, policy.interval_seconds)
        metadata = dict(policy.metadata or {})
        if metadata_updates:
            metadata.update(metadata_updates)
        if no_progress_streak is not None:
            streak = max(0, int(no_progress_streak))
            metadata["no_progress_streak"] = streak
            interval = interval * min(2**streak, _NO_PROGRESS_MAX_BACKOFF_MULTIPLIER)
        updated = replace(
            policy, last_report_at=current, next_due_at=current + interval, metadata=metadata
        )
        self._write_policy(updated)
        return updated

    # LLM: 失败次数、退避长度来自调度层；按原阈值退休并保留失败账。
    # 函数用途: 持久记录一次失败续作及下一次重试或禁用状态。
    def mark_failed(
        self,
        policy_id: str,
        *,
        now: float | None = None,
        backoff_seconds: float,
        failure_count: int,
        retire_after: int = _POLICY_FAILURE_RETIRE_AFTER_COUNT,
    ) -> ProgressPolicy | None:
        """失败续跑记账:写 failure_count/last_failure_at 并退避顺延,超阈值退休。

        backoff_seconds 由调度层按 5min×2^(n-1) 上限 1h 计算(含按 policy_id 确定性
        派生的抖动);本方法只落账,不自己算退避——退避公式是调度策略,存层只持久化。
        连续失败达 retire_after → enabled=False 退休(不再进 due 扫描),失败账目保留
        在 metadata(供复盘)。成功路径 mark_progress_reported 清零复原。
        """
        policy = self.load(policy_id)
        if policy is None:
            return None
        current = now if now is not None else time.time()
        metadata = dict(policy.metadata or {})
        metadata["failure_count"] = max(0, int(failure_count))
        metadata["last_failure_at"] = current
        metadata["last_backoff_seconds"] = float(backoff_seconds)
        retired = int(failure_count) >= max(1, int(retire_after))
        if retired:
            metadata["retired_at"] = current
        updated = replace(
            policy,
            enabled=not retired,
            last_report_at=current,
            next_due_at=current + float(backoff_seconds),
            metadata=metadata,
        )
        self._write_policy(updated)
        return updated

    # LLM: 仅停用尚启用的精确策略，并沿原 last_report_at 记录退休时间。
    # 函数用途: 让不再需要的进度策略退出到期扫描，保留历史文件。
    def disable(self, policy_id: str, *, now: float | None = None) -> ProgressPolicy | None:
        # 退休一个进度策略：把 enabled 置 False，使它从 due 扫描里彻底消失。
        # 用于回收"被观察任务已终态/早已 stale"的后台 watch 策略，避免它被无限续命、
        # 每个间隔唤醒后台主代理发一次 LLM 进度汇报，把 gateway worker 占满（churn 根因）。
        policy = self.load(policy_id)
        if policy is None:
            return None
        if not policy.enabled:
            return policy
        current = now if now is not None else time.time()
        updated = replace(policy, enabled=False, last_report_at=current)
        self._write_policy(updated)
        return updated

    # LLM: The canonical task lifecycle writer calls this exact-task cleanup on every terminal or
    # interrupted transition. Scheduler suppression remains a defensive race/legacy-data backstop.
    # 函数用途: 立即停用一个任务名下全部仍启用的后台续作策略，防止终态任务再次唤醒模型。
    def disable_task(
        self,
        task_id: str,
        *,
        now: float | None = None,
    ) -> tuple[str, ...]:
        selected_task_id = str(task_id or "").strip()
        if not selected_task_id:
            return ()
        retired: list[str] = []
        policies, _load_errors = self.list_report(enabled_only=True)
        for policy in policies:
            if str(policy.task_id or "").strip() != selected_task_id:
                continue
            if self.disable(policy.policy_id, now=now) is not None:
                retired.append(policy.policy_id)
        return tuple(retired)
