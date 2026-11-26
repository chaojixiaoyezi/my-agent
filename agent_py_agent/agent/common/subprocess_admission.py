from __future__ import annotations

# LLM: S7-3 前台工具子进程准入闸门：只在 Gateway 托管作用域（capacity_profile.is_gateway_hosted()）内生效，
#   纯 CLI 进程立即放行返回未记账租约（<kind>:unhosted），不改变 CLI 行为。同线程已持跟踪租约时二次申请返回
#   嵌套空操作租约（<kind>:nested），避免 shell -> sandbox 自死锁。排队使用 threading.Condition 配合有界时间片，
#   轮询取消回调并每次唤醒刷新 ContentionFairShare 饥饿登记（防止 30 秒过期）；释放仅在确认子进程已物理退出后
#   才归还名额，未确认退出保留名额直到 confirm_late_exit() 归还。不导入 gateway_parts。
# 模块用途: 提供按容量画像派生的前台子进程并发准入、owner 公平排队与退出确证名额管理。
import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

from ..observability import health_metrics
from . import capacity_profile
from .owner_fair_share import ContentionFairShare

# 子进程准入排队时单次条件变量等待的时间片上限（秒），用于定期轮询取消回调并刷新公平份额饥饿登记。
SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS = 0.1
# 子进程准入健康快照按活跃占用排序最多展示的 owner 数量上限。
SUBPROCESS_ADMISSION_SNAPSHOT_TOP_OWNERS_COUNT = 8

# 模块日志记录器，仅用于未确认退出名额保留告警。
_logger = logging.getLogger(__name__)
# 全局子进程准入单例的初始化与替换锁。
_global_gate_lock = threading.Lock()
# 进程级子进程准入闸门单例（懒创建）。
_global_gate: SubprocessAdmissionGate | None = None


# 类用途: 表示等待子进程准入名额超过调用方截止时间的超时异常。
class SubprocessAdmissionTimeout(TimeoutError):
    pass


# LLM: 轻量 slots 凭据，仅保存 owner/类别/状态与退出确证标志，绝不持有 Popen、Agent 或请求对象引用。
# 类用途: 表示一次子进程准入租约（已跟踪、未托管旁路或同线程嵌套空操作）。
class SubprocessLease:
    __slots__ = (
        "owner_key",
        "kind",
        "acquired_at",
        "state",
        "exit_confirmed",
        "_tracked",
        "_thread_id",
        "_gate_id",
    )

    # 函数用途: 初始化单次子进程准入租约凭据。
    def __init__(
        self,
        *,
        owner_key: str,
        kind: str,
        acquired_at: float,
        state: str,
        tracked: bool,
        thread_id: int,
        gate_id: int,
    ) -> None:
        self.owner_key = owner_key
        self.kind = kind
        self.acquired_at = acquired_at
        self.state = state
        self.exit_confirmed = True
        self._tracked = tracked
        self._thread_id = thread_id
        self._gate_id = gate_id


# 函数用途: 规范化子进程类别标签，确保计量标签非空且受控。
def _normalize_kind(kind: str) -> str:
    text = str(kind or "tool").strip()
    return text or "tool"


# LLM: 容量解析顺序：显式 capacity > capacity_provider() > 活跃容量画像 derived_subprocess_concurrency() >
#   capacity_profile.effective_cpu_count()[0]（不直接调 os.process_cpu_count）；每次 acquire 至多解析一次。
#   ContentionFairShare 自身无锁，所有调用都在 self._cond 锁内完成；名额归还时 notify_all 唤醒等待者，
#   确保饥饿 owner 立即拿到名额而不必等下一个时间片。
# 类用途: 按宿主容量与 owner 公平份额控制前台子进程并发上限的准入闸门。
class SubprocessAdmissionGate:
    # 函数用途: 创建子进程准入闸门，可选指定固定容量或动态容量提供函数。
    def __init__(
        self,
        *,
        capacity: int | None = None,
        capacity_provider: Callable[[], int] | None = None,
    ) -> None:
        self._capacity = None if capacity is None else max(1, int(capacity))
        self._capacity_provider = capacity_provider
        self._cond = threading.Condition(threading.Lock())
        self._fair = ContentionFairShare(self._capacity or 1)
        self._active = 0
        self._waiting = 0
        self._unconfirmed = 0
        self._by_owner_active: dict[str, int] = {}
        self._by_owner_occupied: dict[str, int] = {}
        self._thread_active: dict[int, int] = {}

    # 函数用途: 按优先级解析当前生效的子进程并发容量上限（至少为 1）。
    def _resolve_capacity(self) -> int:
        if self._capacity is not None:
            return self._capacity
        if self._capacity_provider is not None:
            return max(1, int(self._capacity_provider()))
        profile = capacity_profile._active_profile()
        if profile is not None:
            entry = (profile.get("derived") or {}).get("subprocess_concurrency")
            if isinstance(entry, dict) and type(entry.get("value")) is int:
                return max(1, int(capacity_profile.derived_subprocess_concurrency(floor=1)))
        return max(1, int(capacity_profile.effective_cpu_count()[0]))

    # 函数用途: 在持锁状态下递减映射计数，归零即删除键以保持字典有界。
    @staticmethod
    def _decrement_map_locked(mapping: dict, key: object) -> None:
        remaining = mapping.get(key, 0) - 1
        if remaining > 0:
            mapping[key] = remaining
        else:
            mapping.pop(key, None)

    # LLM: 未托管直接返回未跟踪租约；同线程已持跟踪租约时返回嵌套空操作租约；排队时按有界时间片等待，
    #   锁外轮询 check_cancelled，每次醒来刷新 ContentionFairShare.note_full，超时抛 SubprocessAdmissionTimeout。
    # 函数用途: 为指定 owner 申请一个子进程准入租约，受容量与公平份额约束。
    def acquire(
        self,
        owner_key: str,
        *,
        kind: str = "tool",
        timeout_seconds: float | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ) -> SubprocessLease:
        owner = str(owner_key or "local/main")
        kind_label = _normalize_kind(kind)
        if not capacity_profile.is_gateway_hosted():
            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:unhosted")
            return SubprocessLease(
                owner_key=owner,
                kind=kind_label,
                acquired_at=time.monotonic(),
                state="unhosted",
                tracked=False,
                thread_id=0,
                gate_id=id(self),
            )

        started = time.monotonic()
        if check_cancelled is not None:
            try:
                check_cancelled()
            except BaseException:
                health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:cancelled")
                health_metrics.SUBPROCESS_ADMISSION_WAIT.observe(max(0.0, time.monotonic() - started), kind_label)
                raise

        tid = threading.get_ident()
        cap = self._resolve_capacity()
        deadline = None if timeout_seconds is None else started + max(0.0, float(timeout_seconds))
        nested_lease: SubprocessLease | None = None
        admitted_lease: SubprocessLease | None = None
        timed_out_info: tuple[int, int, int] | None = None

        with self._cond:
            if self._thread_active.get(tid, 0) > 0:
                nested_lease = SubprocessLease(
                    owner_key=owner,
                    kind=kind_label,
                    acquired_at=started,
                    state="nested",
                    tracked=False,
                    thread_id=tid,
                    gate_id=id(self),
                )
            else:
                self._fair.capacity = cap
                queued = False
                try:
                    while True:
                        now = time.monotonic()
                        total = self._active + self._unconfirmed
                        owner_occupied = self._by_owner_occupied.get(owner, 0)
                        holders = len(self._by_owner_occupied)
                        if total < cap and self._fair.admit(owner, owner_occupied, total, holders, now):
                            self._active += 1
                            self._by_owner_active[owner] = self._by_owner_active.get(owner, 0) + 1
                            self._by_owner_occupied[owner] = owner_occupied + 1
                            self._thread_active[tid] = self._thread_active.get(tid, 0) + 1
                            admitted_lease = SubprocessLease(
                                owner_key=owner,
                                kind=kind_label,
                                acquired_at=now,
                                state="active",
                                tracked=True,
                                thread_id=tid,
                                gate_id=id(self),
                            )
                            break

                        # 每次被挡或唤醒都刷新饥饿登记，防止等待超过 30 秒后公平保护过期。
                        self._fair.note_full(owner, owner_occupied, holders, now)

                        if deadline is not None:
                            remaining = deadline - now
                            if remaining <= 0:
                                timed_out_info = (self._active, self._unconfirmed, self._waiting)
                                break
                            wait_slice = min(SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS, remaining)
                        else:
                            wait_slice = SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS

                        if not queued:
                            queued = True
                            self._waiting += 1
                            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:queued")

                        self._cond.wait(timeout=wait_slice)

                        if check_cancelled is not None:
                            self._cond.release()
                            try:
                                check_cancelled()
                            except BaseException:
                                health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:cancelled")
                                health_metrics.SUBPROCESS_ADMISSION_WAIT.observe(
                                    max(0.0, time.monotonic() - started),
                                    kind_label,
                                )
                                raise
                            finally:
                                self._cond.acquire()
                finally:
                    if queued:
                        self._waiting = max(0, self._waiting - 1)

        if nested_lease is not None:
            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:nested")
            return nested_lease

        if timed_out_info is not None:
            active_now, unconfirmed_now, waiting_now = timed_out_info
            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:timeout")
            health_metrics.SUBPROCESS_ADMISSION_WAIT.observe(max(0.0, time.monotonic() - started), kind_label)
            raise SubprocessAdmissionTimeout(
                f"Subprocess admission timed out after {timeout_seconds}s "
                f"(kind={kind_label}, capacity={cap}, active={active_now}, "
                f"unconfirmed={unconfirmed_now}, waiting={waiting_now})"
            )

        assert admitted_lease is not None
        health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:admitted")
        health_metrics.SUBPROCESS_ADMISSION_WAIT.observe(max(0.0, admitted_lease.acquired_at - started), kind_label)
        return admitted_lease

    # LLM: 幂等释放；仅当 exit_confirmed=True 才归还名额并唤醒等待者；exit_confirmed=False 时转为
    #   unconfirmed_retained 保留名额但解除线程嵌套占位，计一次 <kind>:exit_unconfirmed 并记一次告警。
    # 函数用途: 归还子进程准入租约；未确认子进程物理退出时保留名额直到后续确证。
    def release(self, lease: SubprocessLease, *, exit_confirmed: bool = True) -> None:
        if not isinstance(lease, SubprocessLease) or not lease._tracked:
            return
        if lease._gate_id != id(self):
            raise ValueError("lease does not belong to this SubprocessAdmissionGate")
        warn_counts: tuple[int, int] | None = None
        with self._cond:
            if lease.state != "active":
                return
            self._decrement_map_locked(self._thread_active, lease._thread_id)
            self._active = max(0, self._active - 1)
            self._decrement_map_locked(self._by_owner_active, lease.owner_key)
            if exit_confirmed:
                lease.exit_confirmed = True
                lease.state = "released"
                self._decrement_map_locked(self._by_owner_occupied, lease.owner_key)
                self._cond.notify_all()
            else:
                lease.exit_confirmed = False
                lease.state = "unconfirmed_retained"
                self._unconfirmed += 1
                warn_counts = (self._active, self._unconfirmed)
        if warn_counts is not None:
            active_now, unconfirmed_now = warn_counts
            health_metrics.SUBPROCESS_ADMISSION.add(f"{lease.kind}:exit_unconfirmed")
            _logger.warning(
                "subprocess exit unconfirmed; retaining admission slot kind=%s owner=%s active=%s unconfirmed=%s",
                lease.kind,
                lease.owner_key,
                active_now,
                unconfirmed_now,
            )

    # 函数用途: 在事后确认原未确认退出的子进程已物理结束时，归还被保留的准入名额（幂等）。
    def confirm_late_exit(self, lease: SubprocessLease) -> None:
        if not isinstance(lease, SubprocessLease) or not lease._tracked:
            return
        if lease._gate_id != id(self):
            raise ValueError("lease does not belong to this SubprocessAdmissionGate")
        with self._cond:
            if lease.state != "unconfirmed_retained":
                return
            lease.exit_confirmed = True
            lease.state = "released"
            self._unconfirmed = max(0, self._unconfirmed - 1)
            self._decrement_map_locked(self._by_owner_occupied, lease.owner_key)
            self._cond.notify_all()

    # 函数用途: 作为上下文管理器申请并在退出时按 lease.exit_confirmed 归还子进程准入租约。
    @contextmanager
    def slot(
        self,
        owner_key: str,
        *,
        kind: str = "tool",
        timeout_seconds: float | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ):
        lease = self.acquire(
            owner_key,
            kind=kind,
            timeout_seconds=timeout_seconds,
            check_cancelled=check_cancelled,
        )
        try:
            yield lease
        finally:
            self.release(lease, exit_confirmed=bool(lease.exit_confirmed))

    # LLM: 供 /status health 提供者读取；短锁内只复制计数与活跃映射，排序和截断 Top-N 在锁外完成，无 I/O。
    # 函数用途: 返回准入闸门当前容量、活跃数、排队数、未确认退出保留数及有界 Top-N owner 占用快照。
    def snapshot(self) -> dict:
        capacity = self._resolve_capacity()
        with self._cond:
            active = self._active
            waiting = self._waiting
            unconfirmed = self._unconfirmed
            owner_items = list(self._by_owner_active.items())
        owner_items.sort(key=lambda item: (-item[1], item[0]))
        top_owners = dict(owner_items[:SUBPROCESS_ADMISSION_SNAPSHOT_TOP_OWNERS_COUNT])
        return {
            "hosted": capacity_profile.is_gateway_hosted(),
            "capacity": capacity,
            "active": active,
            "waiting": waiting,
            "unconfirmed": unconfirmed,
            "by_owner_active": top_owners,
            "by_owner_total": len(owner_items),
        }


# LLM: 懒初始化全局子进程准入闸门并注册健康快照提供者到 health_metrics（不反向依赖 gateway_parts）。
# 函数用途: 获取进程级共享的子进程准入闸门单例。
def global_subprocess_admission() -> SubprocessAdmissionGate:
    global _global_gate
    gate = _global_gate
    if gate is not None:
        return gate
    with _global_gate_lock:
        if _global_gate is None:
            gate = SubprocessAdmissionGate()
            health_metrics.register_health_provider("subprocess_admission", "gate", gate.snapshot)
            _global_gate = gate
        return _global_gate


# 函数用途: 仅限测试使用：用新闸门替换全局单例并同步替换健康快照提供者。
def reset_global_subprocess_admission_for_tests(*, capacity: int | None = None) -> SubprocessAdmissionGate:
    global _global_gate
    gate = SubprocessAdmissionGate(capacity=capacity)
    with _global_gate_lock:
        _global_gate = gate
        health_metrics.register_health_provider("subprocess_admission", "gate", gate.snapshot)
    return gate
