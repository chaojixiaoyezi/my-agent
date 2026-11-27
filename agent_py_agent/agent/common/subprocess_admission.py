from __future__ import annotations

# LLM: S7-3 前台工具子进程准入闸门：只在 Gateway 托管作用域（capacity_profile.is_gateway_hosted()）内生效，
#   纯 CLI 进程立即放行返回未记账租约（<kind>:unhosted），不改变 CLI 行为。同线程已持跟踪租约时二次申请返回
#   嵌套租约（<kind>:nested），借用外层名额，避免 shell -> sandbox 自死锁；嵌套只按线程身份判定，所以只能在
#   同步、不让出线程的单线程区段内持有租约（T6-22）。排队使用 threading.Condition 配合有界时间片，
#   轮询取消回调并每次唤醒刷新 ContentionFairShare 饥饿登记（防止 30 秒过期）；释放仅在确认子进程已物理退出后
#   才归还名额。未确认退出时保留名额：调用方留下退出探针的，由后台确证线程在子进程物理退出后归还（T7-02）；
#   确证先于释放到达也不丢（T6-01）；嵌套租约未确认退出时单独保留一个名额（T6-12）。不导入 gateway_parts。
#   同一实现另建一个进程内子代理 runner 准入单例（global_runner_admission，T7-10/T7-17），与前台子进程分开计数。
# 模块用途: 提供按容量画像派生的前台子进程并发准入、owner 公平排队与退出确证名额管理。
import contextvars
import logging
import os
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
# 未确认退出的保留名额由后台确证线程按此间隔（秒）逐个探测子进程是否已物理退出，探到即归还名额。
SUBPROCESS_LATE_EXIT_POLL_SECONDS = 1.0

# 模块日志记录器，仅用于未确认退出名额保留告警。
_logger = logging.getLogger(__name__)
# 全局子进程准入单例的初始化与替换锁。
_global_gate_lock = threading.Lock()
# 进程级子进程准入闸门单例（懒创建）。
_global_gate: SubprocessAdmissionGate | None = None
# 进程级子代理 runner 准入闸门单例（懒创建），与前台子进程闸门分开计数。
_runner_gate: SubprocessAdmissionGate | None = None


# 类用途: 表示等待子进程准入名额超过调用方截止时间的超时异常。
class SubprocessAdmissionTimeout(TimeoutError):
    pass


# LLM: 轻量 slots 凭据，只保存 owner/类别/状态与退出确证事实，不持有 Agent 或请求对象引用。exit_probe 只在子进程
#   退出未确认时由调用方留下（通常是绑定 Popen.poll 的闭包），名额归还时清空，不会长期钉住 Popen。
# 类用途: 表示一次子进程准入租约（已跟踪、未托管旁路或同线程嵌套）。
class SubprocessLease:
    __slots__ = (
        "owner_key",
        "kind",
        "acquired_at",
        "state",
        "exit_confirmed",
        "exit_probe",
        "_exit_seen",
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
        self.exit_probe: Callable[[], bool] | None = None
        self._exit_seen = False
        self._tracked = tracked
        self._thread_id = thread_id
        self._gate_id = gate_id


# 函数用途: 规范化子进程类别标签，确保计量标签非空且受控。
def _normalize_kind(kind: str) -> str:
    text = str(kind or "tool").strip()
    return text or "tool"


# LLM: 前台调用方在 slot 退出前调用：没有启动子进程（proc 为空）或替身没有 poll 视为已确认；poll 未见退出时留下
#   退出探针，slot 归还时交给后台确证线程，子进程物理退出后自动归还名额，不再永久占着（T7-02）。
# 函数用途: 按子进程物理回收结果标记租约的退出确证事实与后续探针。
def record_lease_process_exit(lease: SubprocessLease, proc: object | None) -> None:
    poll = getattr(proc, "poll", None) if proc is not None else None
    if not callable(poll):
        lease.exit_confirmed = True
        lease.exit_probe = None
        return
    lease.exit_confirmed = poll() is not None
    lease.exit_probe = None if lease.exit_confirmed else (lambda: poll() is not None)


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
        self._by_owner_waiting: dict[str, int] = {}
        self._thread_active: dict[int, int] = {}
        self._late_exit: dict[int, SubprocessLease] = {}
        self._reaper_running = False
        # Q-02：显式唤醒代次（wake_waiters 加一），等待者入睡前比对，不丢锁外检查空档里落地的唤醒。
        self._wake_gen = 0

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

    # LLM: 未托管直接返回未跟踪租约；同线程已持跟踪租约时返回嵌套租约；排队时按有界时间片等待，
    #   锁外轮询 check_cancelled，每次被挡刷新 ContentionFairShare.note_full，超时抛 SubprocessAdmissionTimeout。
    #   T6-16：排队后每轮先核期限，过期的请求不再领取刚空出的名额；T6-11：期限已到不再登记饥饿，owner 最后一个
    #   等待者未获准入就离开（超时或取消）时撤掉它的饥饿登记并唤醒其他等待者，不让幽灵饥饿记录挡住空闲名额。
    #   Q-02：on_queued 在第一次进入排队时于锁外调用一次（先于第一次等待），可抛出撤回这次排队，按取消计数。
    #   唤醒代次在第一次撤回检查前取快照、每次入睡前比对：撤回事实落在锁外检查与入睡之间时不睡满时间片。
    # 函数用途: 为指定 owner 申请一个子进程准入租约，受容量与公平份额约束。
    def acquire(
        self,
        owner_key: str,
        *,
        kind: str = "tool",
        timeout_seconds: float | None = None,
        check_cancelled: Callable[[], None] | None = None,
        on_queued: Callable[[], None] | None = None,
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

        self._maybe_restart_late_exit_reaper()
        started = time.monotonic()
        wake_seen = self._wake_gen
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
                        if queued and deadline is not None and now >= deadline:
                            timed_out_info = (self._active, self._unconfirmed, self._waiting)
                            break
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

                        if deadline is not None:
                            remaining = deadline - now
                            if remaining <= 0:
                                timed_out_info = (self._active, self._unconfirmed, self._waiting)
                                break
                            wait_slice = min(SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS, remaining)
                        else:
                            wait_slice = SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS

                        # 每次被挡都刷新饥饿登记，防止等待超过 30 秒后公平保护过期。
                        self._fair.note_full(owner, owner_occupied, holders, now)

                        if not queued:
                            queued = True
                            self._waiting += 1
                            self._by_owner_waiting[owner] = self._by_owner_waiting.get(owner, 0) + 1
                            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:queued")
                            if on_queued is not None:
                                self._call_unlocked(on_queued, kind_label, started)
                                continue

                        if self._wake_gen == wake_seen:
                            self._cond.wait(timeout=wait_slice)
                        wake_seen = self._wake_gen

                        if check_cancelled is not None:
                            self._call_unlocked(check_cancelled, kind_label, started)
                finally:
                    if queued:
                        self._waiting = max(0, self._waiting - 1)
                        self._decrement_map_locked(self._by_owner_waiting, owner)
                        if admitted_lease is None and owner not in self._by_owner_waiting:
                            self._fair.forget(owner)
                            self._cond.notify_all()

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

    # LLM: 调用方持 self._cond；放锁调用、返回前重新持锁。回调抛出时按一次取消计数并观测等待时长后原样上抛，
    #   由 acquire 的 finally 撤销排队登记。
    # 函数用途: 在锁外调用排队期间的撤回检查或排队回调。
    def _call_unlocked(self, check: Callable[[], None], kind_label: str, started: float) -> None:
        self._cond.release()
        try:
            check()
        except BaseException:
            health_metrics.SUBPROCESS_ADMISSION.add(f"{kind_label}:cancelled")
            health_metrics.SUBPROCESS_ADMISSION_WAIT.observe(max(0.0, time.monotonic() - started), kind_label)
            raise
        finally:
            self._cond.acquire()

    # LLM: Q-02：停止中断与宿主关门不在名额归还路径上，排队者只能被显式唤醒才能及时离开；全部唤醒，各自在锁外撤回检查里
    #   判断是不是自己，不是的照常回去等（停止、关门都是罕见事件）。撤回事实先于本调用落地，代次加一让正在锁外检查、
    #   还没入睡的等待者也不会错过这次唤醒。
    # 函数用途: 唤醒本闸门全部排队等待者，让它们立即重做撤回检查。
    def wake_waiters(self) -> None:
        with self._cond:
            self._wake_gen += 1
            self._cond.notify_all()

    # LLM: 幂等释放。已确认退出（参数或先到的 confirm_late_exit 事实）才归还名额并唤醒等待者；未确认时转为
    #   unconfirmed_retained 保留名额但解除线程嵌套占位，计一次 <kind>:exit_unconfirmed 并记一次告警，留了探针的
    #   交给后台确证线程。嵌套租约本不占名额：确认退出即结束；未确认时为它的子进程单独保留一个名额（可暂超容量，
    #   只会让新准入多等），不让外层归还时把仍活着的内层子进程一并放掉（T6-12）。
    # 函数用途: 归还子进程准入租约；未确认子进程物理退出时保留名额直到后续确证。
    def release(
        self,
        lease: SubprocessLease,
        *,
        exit_confirmed: bool = True,
        exit_probe: Callable[[], bool] | None = None,
    ) -> None:
        if not isinstance(lease, SubprocessLease) or lease.state not in ("active", "nested"):
            return
        if lease._gate_id != id(self):
            raise ValueError("lease does not belong to this SubprocessAdmissionGate")
        self._maybe_restart_late_exit_reaper()
        warn_counts: tuple[int, int] | None = None
        start_reaper = False
        with self._cond:
            if lease.state == "active":
                self._decrement_map_locked(self._thread_active, lease._thread_id)
                self._active = max(0, self._active - 1)
                self._decrement_map_locked(self._by_owner_active, lease.owner_key)
                if exit_confirmed or lease._exit_seen:
                    lease.exit_confirmed = True
                    lease.exit_probe = None
                    lease.state = "released"
                    self._decrement_map_locked(self._by_owner_occupied, lease.owner_key)
                    self._cond.notify_all()
                    return
            elif lease.state == "nested":
                if exit_confirmed or lease._exit_seen:
                    lease.exit_confirmed = True
                    lease.exit_probe = None
                    lease.state = "released"
                    return
                self._by_owner_occupied[lease.owner_key] = self._by_owner_occupied.get(lease.owner_key, 0) + 1
                lease._tracked = True
            else:
                return
            lease.exit_confirmed = False
            lease.state = "unconfirmed_retained"
            self._unconfirmed += 1
            warn_counts = (self._active, self._unconfirmed)
            lease.exit_probe = exit_probe
            if exit_probe is not None:
                self._late_exit[id(lease)] = lease
                if not self._reaper_running:
                    self._reaper_running = start_reaper = True
        if start_reaper:
            self._start_late_exit_reaper()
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

    # LLM: 幂等。保留中的租约归还名额并移出确证清单；仍在用的租约（active / nested）只记下"已退出"这一单调事实，
    #   随后的 release 据此直接归还，确证先于释放到达也不会让名额永久保留（T6-01）。
    # 函数用途: 在事后确认子进程已物理结束时，归还被保留的准入名额。
    def confirm_late_exit(self, lease: SubprocessLease) -> None:
        if not isinstance(lease, SubprocessLease) or lease.state == "unhosted":
            return
        if lease._gate_id != id(self):
            raise ValueError("lease does not belong to this SubprocessAdmissionGate")
        with self._cond:
            if lease.state in ("active", "nested"):
                lease._exit_seen = True
                return
            if lease.state != "unconfirmed_retained":
                return
            lease.exit_confirmed = True
            lease.exit_probe = None
            lease.state = "released"
            self._late_exit.pop(id(lease), None)
            self._unconfirmed = max(0, self._unconfirmed - 1)
            self._decrement_map_locked(self._by_owner_occupied, lease.owner_key)
            self._cond.notify_all()
        health_metrics.SUBPROCESS_ADMISSION.add(f"{lease.kind}:late_exit_confirmed")

    # LLM: 确证线程在空白 contextvars 上下文里启动（不继承调用方的凭据/脱敏绑定）。起不来时撤回运行标记，下一次
    #   acquire/release 再试（Q-11）；名额照旧保留（宁可少放，不能放掉仍活着的子进程），不让 release 在 finally 里抛出盖住原异常。
    # 函数用途: 启动未确认退出租约的后台确证线程。
    def _start_late_exit_reaper(self) -> None:
        thread = threading.Thread(target=self._late_exit_reaper, name="subprocess-late-exit", daemon=True)
        try:
            contextvars.Context().run(thread.start)
        except Exception as error:  # noqa: BLE001 线程起不来只影响及时归还，不影响正确性
            with self._cond:
                self._reaper_running = False
            _logger.warning("subprocess late-exit reaper did not start: %s", error)

    # LLM: Q-11：起线程失败后只撤了运行标记，已登记的待确证名额没人再探。每次 acquire/release 先无锁快查，有待确证租约
    #   而确证线程不在运行时进锁复核并重新拉起，不依赖再出现新的未确认租约。常见路径只是两次无锁读。
    # 函数用途: 有待确证的保留名额而确证线程不在运行时重新启动它。
    def _maybe_restart_late_exit_reaper(self) -> None:
        if not self._late_exit or self._reaper_running:
            return
        with self._cond:
            if not self._late_exit or self._reaper_running:
                return
            self._reaper_running = True
        self._start_late_exit_reaper()

    # LLM: 每轮锁内复制清单、锁外逐个探测（Popen.poll 会做 waitpid），探到退出即 confirm_late_exit；清单为空时在锁内
    #   撤掉运行标记后退出，与新登记不会错过。探针抛异常按"仍未确认"处理，名额继续保留。清单不超过保留名额数。
    # 函数用途: 轮询未确认退出的保留租约，子进程物理退出后归还名额。
    def _late_exit_reaper(self) -> None:
        while True:
            with self._cond:
                leases = list(self._late_exit.values())
                if not leases:
                    self._reaper_running = False
                    return
            for lease in leases:
                probe = lease.exit_probe
                try:
                    exited = probe is not None and bool(probe())
                except Exception:  # noqa: BLE001 探不到不等于已退出
                    exited = False
                if exited:
                    self.confirm_late_exit(lease)
            time.sleep(SUBPROCESS_LATE_EXIT_POLL_SECONDS)

    # 函数用途: 作为上下文管理器申请并在退出时按 lease.exit_confirmed / exit_probe 归还子进程准入租约。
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
            self.release(lease, exit_confirmed=bool(lease.exit_confirmed), exit_probe=lease.exit_probe)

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


# 函数用途: runner 准入容量：gateway_global_inflight_limit 在本进程的生效值（显式配置优先，其次画像派生值）。
def _runner_admission_capacity() -> int:
    return capacity_profile.recorded_capacity_value(
        "gateway_global_inflight_limit",
        default=int(capacity_profile.capacity_floor("gateway_global_inflight_limit")),
    )


# LLM: S7（T7-10/T7-17）Gateway 进程内子代理 runner 的统一准入：沿用同一套 owner 公平排队、取消轮询与未托管旁路，
#   但与前台子进程闸门分开计数，同线程嵌套也只在本闸门内判定。子代理大部分时间在等模型回复，容量按 I/O 型在途上限
#   gateway_global_inflight_limit 取，不按进程 RSS 公式；所有批次、各层子代理合计不超过它，长期值守的子代理只占一个名额。
# 函数用途: 获取进程级共享的子代理 runner 准入闸门单例。
def global_runner_admission() -> SubprocessAdmissionGate:
    global _runner_gate
    gate = _runner_gate
    if gate is not None:
        return gate
    with _global_gate_lock:
        if _runner_gate is None:
            gate = SubprocessAdmissionGate(capacity_provider=_runner_admission_capacity)
            health_metrics.register_health_provider("subprocess_admission", "runner_gate", gate.snapshot)
            _runner_gate = gate
        return _runner_gate


# 函数用途: 仅限测试使用：用新的 runner 准入闸门替换单例（不给容量时按生效配置取），同步替换健康快照提供者。
def reset_global_runner_admission_for_tests(*, capacity: int | None = None) -> SubprocessAdmissionGate:
    global _runner_gate
    gate = SubprocessAdmissionGate(
        capacity=capacity,
        capacity_provider=None if capacity is not None else _runner_admission_capacity,
    )
    with _global_gate_lock:
        _runner_gate = gate
        health_metrics.register_health_provider("subprocess_admission", "runner_gate", gate.snapshot)
    return gate


# LLM: fork 出的子进程不继承父进程的计数、等待者与确证线程（线程在子进程里不存在）；单例锁可能正被父进程别的线程
#   持有，一并换新（T7-08）。子进程第一次用闸门时重新创建并重新登记健康提供者。
# 函数用途: 在 fork 出的子进程里丢弃继承的全局闸门、runner 闸门与其初始化锁。
def _reset_global_gate_after_fork() -> None:
    global _global_gate, _runner_gate, _global_gate_lock
    _global_gate = None
    _runner_gate = None
    _global_gate_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_global_gate_after_fork)
