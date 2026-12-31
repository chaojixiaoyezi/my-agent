# LLM: 派发仍使用原 Repository、SessionTask 和 Wake；事件与时间只是同一原运行的不同触发器，不新增队列或执行循环。
#   同拍共享候选发现和有界判空索引，已持有的续点、消费核查、续租、历史和通知仍按各自事实推进。
# 模块用途: 组合原 scheduler 派发步骤并在唤醒前收口退休事件，避免服务类增长为第二执行器。
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from heapq import heappop, heappush

from ..assets import AssetLockBusy
from ..common import cache_freshness
from ..common.cancellation import ToolCancelled
from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES
from .repository import (
    _TERMINAL_RUN_STATUSES,
    SchedulerCancelCleanupProof,
    SchedulerHistoryIndexPending,
    SchedulerNotFoundError,
    SchedulerRepository,
    SchedulerStateError,
    SchedulerStoreBusyError,
    SchedulerTickBudgetExhausted,
    _check_scheduler_write_budget,
    _claim_matches,
    scheduler_tick_deadline,
)
from .schedule import log_scheduler_latency, monitor_dispatch_after, scheduler_due_owner_key

_LOGGER = logging.getLogger(__name__)
# 失败相位的退避和相同阻塞诊断最多每 30 秒重试或记录一次。
_PHASE_MAX_RETRY_SECONDS = 30.0
# 已完成的提醒扫描隔一段时间才重开，避免反复扫描无变化的作业。
_ATTENTION_WAKE_SCAN_INTERVAL_SECONDS = 30.0
# 一条等待运行用满本片仍结不清时只退避它自己：首次 30 秒，之后翻倍，最长十分钟。
_SETTLE_RETRY_MAX_SECONDS = 600.0
# 每个 owner 进程内最多记这么多条结清退避；超出丢最早一条，只会让它提前重试一次。
_SETTLE_RETRY_TRACK_COUNT = 256


@dataclass
class SchedulerTickPage:
    """单阶段保留处理键或续扫状态；一次不可抢占的操作完成后才推进。"""

    deadline: float
    limit: int
    after: object = None
    examined: int = field(default=0, init=False)
    resume_phase: bool = field(default=False, init=False)
    attention_recheck_due: bool = field(default=False, init=False)
    yield_after: bool = field(default=False, init=False)
    store_witness: tuple | None = field(default=None, init=False, repr=False)
    discovery: object = field(default=None, init=False, repr=False)
    due_scan_started_at: float | None = field(default=None, init=False)
    recovery_pending: bool = field(default=False, init=False)
    trace_run: dict | None = field(default=None, init=False)
    trace_stage: str = field(default="", init=False)
    trace_outcome: str = field(default="", init=False)

    def expired(self):
        return time.monotonic() >= self.deadline

    def prepare_keys(self, load_rows, keys_for_row):
        """在冷读前登记续点。扫描只读同一代，消费前由各权威入口复核。"""
        if self.after is None:
            self.after = _OrderedKeySweep()
        sweep = self.after
        if not sweep.scan_complete:
            if sweep.rows is None:
                sweep.rows = iter(load_rows())
            for _ in range(STORAGE_LANE_SLICE_ENTRIES):
                if self.expired():
                    return None
                row = next(sweep.rows, None)
                if row is None:
                    sweep.rows = None
                    sweep.scan_complete = True
                    break
                for key in keys_for_row(*row):
                    heappush(sweep.keys, key)
            if not sweep.scan_complete:
                return None
        if not sweep.pending:
            sweep.pending = [heappop(sweep.keys) for _ in range(min(self.limit, len(sweep.keys)))]
        return sweep.pending

    def prepared_keys(self, candidates):
        for key in candidates:
            if self.expired():
                return
            self.examined += 1
            yield key

    def consume_keys(self, candidates):
        """逐键消费以便异常保留正在执行的义务。"""
        for key in self.prepared_keys(tuple(candidates)):
            yield key
            self.complete_keys()
            self.examined = 0

    def complete_keys(self):
        sweep = self.after
        del sweep.pending[:self.examined]
        if sweep.scan_complete and not sweep.keys and not sweep.pending:
            self.after = None


@dataclass
class _OrderedKeySweep:
    rows: object = None
    scan_complete: bool = False
    keys: list = field(default_factory=list)
    pending: list = field(default_factory=list)
    inputs: object = None
    draft: object = None
    reservation_limit: int | None = None
    retired_generation: str | None = None
    attention_generation: str | None = None
    reviewed_retry: tuple[str, _CancelRetry] | None = None


# LLM: 资产批量恢复照旧先做；随后收敛 owner 构造时因写锁繁忙延后的旧监控别名迁移（同一拍预算，忙则按原阶段退避重试）。
# 函数用途: 调度拍 asset 阶段。
def _asset_phase(repo):
    result = repo.recover_pending_asset_batch()
    converge = getattr(repo, "converge_deferred_monitor_aliases", None)
    if converge is not None:
        converge()
    return result


# 只缓存“肯定没有候选”的条件，不缓存授权、续租、历史结论或已准备的操作。
_DISCOVERY_PHASES = frozenset({"waiting", "cancel", "recover", "due", "event", "dispatch"})


@dataclass(frozen=True)
class _PhaseIndex:
    identity: tuple
    trusted: bool
    waiting: bool
    cancel: bool
    recover: bool
    due: float
    event: bool
    dispatch: float
    queue_deadline: float
    local_claims: dict | None

    # 函数用途: 只留一页本进程已开工的领取字段，不能跨拍持有任务正文或整本账。
    @staticmethod
    def _local_claims(runs):
        if len(runs) > STORAGE_LANE_SLICE_ENTRIES:
            return None
        claims = {}
        for key, run in runs.items():
            if (run.get("status") != "running" or run.get("runner_pid") != os.getpid()
                    or run.get("run_id") != key or not _claim_matches(run, run.get("claim_id"))):
                return None
            claims[key] = {name: run.get(name) for name in (
                "status", "claim_id", "claim_epoch", "claim_expires_at", "updated_at",
                "runner_pid", "runner_start_time",
            )}
        return claims

    @classmethod
    def select(cls, source, jitter, previous):
        """每代账本只看一遍。正文刚解析完，这一遍比解析便宜得多，账本多长都不再退回逐阶段翻页。"""
        store = source.store
        runs, jobs = store["runs"], store["jobs"]
        if source.generation is None or source.content is None:
            return None
        # 时间戳不代替正文。跨拍只留下微型判空索引，不保留 owner 账本和运行上下文。
        trusted = source.trusted_at_read
        identity = (source.generation, tuple(sorted(store["owner"].items())), jitter,
                    None if trusted else hashlib.blake2b(source.content, digest_size=16).digest())
        if previous is not None and previous.identity == identity and previous.trusted == trusted:
            return previous
        waiting = cancel = event = False
        due = dispatch = queue_deadline = math.inf
        try:
            for job in jobs.values():
                if not isinstance(job, Mapping):
                    return None
                cancel |= bool(job.get("cancel_pending_run_ids"))
                event |= bool(job.get("event_source_state"))
                if job.get("status") == "active":
                    at = float(job.get("next_run_at") or 0.0)
                    backoff = float(job.get("backoff_until") or 0.0)
                    if at > 0:
                        due = min(due, max(at, backoff))
            for run in runs.values():
                if not isinstance(run, Mapping):
                    return None
                status = run.get("status")
                cancel |= bool(run.get("cancel_requested_at"))
                if status == "queued":
                    if run.get("queue_deadline_at"):
                        queue_deadline = min(queue_deadline, float(run["queue_deadline_at"]))
                    dispatch = min(dispatch, monitor_dispatch_after(
                        run, owner_id=store["owner"]["id"], window_seconds=jitter,
                    ))
                elif status in ("claimed", "running"):
                    # 时钟可以独立换代；不从 JSON 领取期限推测是否跳过对账或恢复。
                    waiting = True
                else:
                    # 等待、旧版终态或不完整记录交还原始流程。
                    return None
        except (TypeError, ValueError, OverflowError):
            return None
        return cls(identity, trusted, waiting, cancel, bool(runs), due, event, dispatch, queue_deadline,
                   cls._local_claims(runs))

    def still_empty(self, repo, witness, jitter, now):
        # 监督未提供本拍证据时自己复核同一代。本进程已开工的领取另在恢复阶段核实。
        if (not self.trusted or self.local_claims is None or self.cancel or self.event or now >= self.due
                or tuple(sorted(repo.owner.items())) != self.identity[1] or jitter != self.identity[2]):
            return False
        try:
            if witness is None:
                witness = (repo, repo._claim_store_generation())
            if not witness or witness[0] is not repo or witness[1] != self.identity[0]:
                return False
            stamp = cache_freshness.cache_stat_signature(repo.store_path.stat(follow_symlinks=False))
        except OSError:
            return False
        return (cache_freshness.cache_entry_trustworthy(max(stamp[3:]))
                and self.identity[0] == json.dumps(stamp) and not repo._foreign_asset_batch_visible())

    def needs(self, phase, now):
        if phase == "due":
            return now >= self.due
        if phase == "dispatch":
            return now >= self.dispatch
        return getattr(self, phase)


class SchedulerTickProgress:
    """一个 owner 的准备阶段轮询；权威操作各自按原账本提交。"""

    def __init__(self):
        self.phase = 0
        self.after = {}
        self._exhausted_phase = None
        self._due_scan_started_at = None
        self.history_pending = False
        self._history_offered = False
        self._phase_waits = {}
        self._held_log_at = {}
        self._latency_started = {}
        self._latency_logged = {}
        self._attention_scan_after = 0.0
        self.attention_request = self._attention_seen = None
        self._healthy_channels = None
        self._retired_generation = self._attention_start_generation = None
        self._attention_empty_generation = None
        self._reviewed_retry = None
        self.cancel_retries = OrderedDict()
        self.deleted_recheck = None
        self.deleted_write_retry = None
        self._offered_recheck = None
        self._cleanup_check_due = False
        self.settle_retries = {}
        self._idle_proof = None
        self._phase_index = None

    def take_settlement_check(self):
        """主拍收割本代车道后只消费一次提示，不代替退役车道的持久核验。"""
        if self._cleanup_check_due:
            self._cleanup_check_due = False
            return True
        if self.deleted_recheck is self._offered_recheck or self.cold_recheck() is None:
            return False
        self._offered_recheck = self.deleted_recheck
        return True

    def cold_recheck(self):
        """等待任务查无后续、首次取消也查无任务，且没有别的在途阶段。"""
        hint = self.deleted_recheck
        if (hint is None or not hint.current() or self.pending() or self.settle_retries
                or len(self.cancel_retries) != 1):
            return None
        retry = self.cancel_retries.get(hint.run_id)
        if (type(retry) is not _CancelRetry or not retry.unavailable or retry.archived or retry.attempts != 1
                or retry.held or retry.requested_at != hint.requested_at
                or retry.attempted_at + retry.delay < hint.due):
            # 若停止阶段配置的复查更早，仍由原实例按原时点继续，不能推迟到第二份证据。
            return None
        return hint

    def _has_pending_asset_batch(self, repo) -> bool:
        from ..assets import asset_root_lock_held
        from ..assets.workspace_assets import _BATCH_FILE
        from ..common.nofollow_fs import regular_file_exists_beneath

        if repo._foreign_asset_batch_visible():
            return True
        root = getattr(repo, "root", None)
        # 只有正持有根锁时，前一眼才略过了自己的在途批量。
        if root is not None and root.parts[-2:] == ("data", "scheduler") and asset_root_lock_held(root.parent.parent):
            return regular_file_exists_beneath(root.parent.parent, (_BATCH_FILE,))
        return False

    def _history_idle_token(self, repo):
        try:
            if not isinstance(repo, SchedulerRepository):
                return None
            info = repo._tick_history_info()
            if info is None or not info.st_size:  # 还没有一轮结束过，没有可回填的行
                return ("new",)
            stamp = repo._history_index.planning_stamp(info)
        except (OSError, SchedulerStateError):
            # 历史被清理或暂不可读，只撤销快路；由原历史阶段保留续点，不阻断其它阶段。
            return None
        # 只复用历史阶段已经确认回填、退代清理均完成的同一代，不延长它的复核期限。
        completed = getattr(repo, "_history_maintenance_complete", None)
        if stamp is None or completed is None or completed[0] != stamp or time.monotonic() >= completed[1]:
            return None
        return ("stamp", stamp)

    @staticmethod
    def _idle_store_generation(repo):
        try:
            return repo._claim_store_generation()
        except OSError:
            return None

    def _trusted_attention_start(self, repo):
        from ..common import cache_freshness

        # A ledger read inside the coarse timestamp window cannot become a
        # negative witness by merely aging in a paginated sweep or tick cache.
        path = getattr(repo, "store_path", None)
        if (path is None or not callable(getattr(repo, "_claim_store_generation", None))
                or getattr(repo, "_bounded_store_source", None) is not None):
            return None
        generation = self._idle_store_generation(repo)
        if generation is None:
            return None
        try:
            st = path.stat(follow_symlinks=False)
        except OSError:
            return None
        if not cache_freshness.cache_entry_trustworthy(max(st.st_mtime_ns, st.st_ctime_ns)):
            return None
        return generation if self._idle_store_generation(repo) == generation else None

    def _has_pending_recovery_intent(self, repo) -> bool:
        from ..runtime_db.recovery_guard import runtime_db_recovery_pending, sqlite_wakeup

        # 判空只问恢复意图是否存在。现看标志，不预读借连接才用的库、抢救请求与代次锁。
        with sqlite_wakeup(False):
            return any(runtime_db_recovery_pending(component.path)
                       for component in (repo._claim_clock, repo._history_index))

    def _supervision_idle(self, service, repo, generation):
        from .active_run_closeout import RoundSupervision

        supervisor = getattr(service, "round_supervision", None)
        repair = getattr(service, "_gateway_history_repair", None)
        if supervisor is None and repair is None:
            return True
        if (generation is None or generation != self._retired_generation or not callable(repair)
                or type(supervisor) is not RoundSupervision or supervisor.agent.scheduler_repository is not repo
                or supervisor.future is not None):
            return False
        # Only a completed, empty check for this exact ledger can stand in for the watchdog.
        # A delayed deadline is still work; completed futures have to be harvested as well.
        if supervisor._generation == generation and supervisor._next_at != 0:
            return False
        hint = getattr(repo, "_round_check_hint", None)
        if hint is not None:
            if not isinstance(hint, tuple) or len(hint) != 2:
                return False
            if hint[0] == generation:
                return hint[1] == 0
        return supervisor._generation == generation and supervisor._next_at == 0

    def _retry_idle(self, generation):
        # Preserve the retry ledger and its ordinary expiry. Only a single, unchanged
        # frozen entry can be rechecked in constant time against this generation's review.
        if not self.cancel_retries:
            return True
        if (generation is None or generation != self._retired_generation
                or self._reviewed_retry is None or len(self.cancel_retries) != 1):
            return False
        key, retry = self._reviewed_retry
        return self.cancel_retries.get(key) is retry

    def _try_idle_fast_path(self, service, repo, *, now) -> bool:
        proof = self._idle_proof
        if (proof is None or self.pending() or not self._retry_idle(proof[0])
                or not self._supervision_idle(service, repo, proof[0])
                or getattr(repo, "_monitor_aliases_deferred", False)):
            return False
        store_gen, history_token, next_due_at, attention_seen = proof
        if (now >= next_due_at
                or self.attention_request is not attention_seen
                or time.monotonic() >= self._attention_scan_after):
            self._idle_proof = None
            return False
        if self._has_pending_asset_batch(repo) or self._has_pending_recovery_intent(repo):
            self._idle_proof = None
            return False
        if self._idle_store_generation(repo) != store_gen:
            self._idle_proof = None
            return False
        if self._history_idle_token(repo) != history_token:
            self._idle_proof = None
            return False
        return True

    def _record_idle_proof(self, service, repo) -> None:
        self._idle_proof = None
        if self.history_pending or getattr(repo, "_monitor_aliases_deferred", False):
            return
        claim_gen = getattr(repo, "_claim_store_generation", None)
        hist_index = getattr(repo, "_history_index", None)
        source = getattr(repo, "_bounded_store_source", None)
        store_path = getattr(repo, "store_path", None)
        if not callable(claim_gen) or hist_index is None or source is None or store_path is None:
            return
        store = source.store
        generation = getattr(source, "generation", None)
        if (store.get("runs") or generation is None or not self._retry_idle(generation)
                or not self._supervision_idle(service, repo, generation)):
            return
        if self._has_pending_asset_batch(repo) or self._has_pending_recovery_intent(repo):
            return
        min_due = math.inf
        # The ordinary bounded attention sweep already visited these tombstones. Never
        # enumerate them again at the end of a gateway tick.
        jobs = {} if self._retired_generation == generation else store.get("jobs") or {}
        for job in jobs.values():
            if not isinstance(job, Mapping) or job.get("status") != "active":
                continue
            if job.get("event_source") or job.get("event_source_state") or job.get("rules"):
                return
            due = job.get("next_run_at")
            if isinstance(due, (int, float)) and math.isfinite(due):
                # 连续失败的监控退避期里不会到点；它停在过去的应跑时刻不能让空拍证明永远不成立。
                min_due = min(min_due, max(float(due), float(job.get("backoff_until") or 0.0)))
            else:
                return
        try:
            st = store_path.stat()
        except OSError:
            return
        if not cache_freshness.cache_entry_trustworthy(max(st.st_mtime_ns, st.st_ctime_ns)):
            return
        gen = self._idle_store_generation(repo)
        if gen is None or gen != source.generation:
            return
        history_token = self._history_idle_token(repo)
        if history_token is None:
            return
        self._idle_proof = (gen, history_token, min_due, self._attention_seen)

    def pending(self):
        return bool(
            self.phase or self._exhausted_phase or self._phase_waits or self.history_pending
            or self.attention_request is not self._attention_seen
            or any(key is not None for key in self.after.values())
        )

    def continuable(self):
        """本轮阶段推进中途、连续耗尽待重试或未退避阶段的分页续点；历史回填与退避等待留给下一次访问。"""
        current = time.monotonic()
        return bool(self.phase or self._exhausted_phase or any(
            key is not None and self._phase_waits.get(name, (0.0, 0.0))[0] <= current
            for name, key in self.after.items()
        ))

    def run(self, service, *, now, deadline, limit, notify, ready_wake_ids, direct_history=False):
        repo = service.repository
        if self._due_scan_started_at is None:
            self._due_scan_started_at = now
        check = service._begin_due_check()
        idle = self._try_idle_fast_path(service, repo, now=now)
        # 规划线程只做异步投递，不能被本 owner 的准入核验拖到片末。车道自己回填时先派发。
        planner_repair = None if direct_history else getattr(service, "_gateway_history_repair", None)
        advance_history = planner_repair or repo._advance_history_index_slice
        history = ("history", lambda page: advance_history(deadline=deadline))
        supervisor = getattr(service, "round_supervision", None)
        if self.phase == 0:
            self._history_offered = False
            scan_attention = self.after.get("attention") is None and (
                self.attention_request is not self._attention_seen or time.monotonic() >= self._attention_scan_after
            )
            if scan_attention:
                # 下一次提醒扫描才换掉代次。历史晚几拍补齐也要能核对已经看完的同一代。
                self._attention_start_generation = None
            if (not idle and supervisor is not None and callable(getattr(service, "_gateway_history_repair", None))
                    and scan_attention and time.monotonic() < deadline):
                self._attention_start_generation = self._trusted_attention_start(repo)
        # 让出一个分片不代表上一页已提交。保留下一阶段的游标，不能让本拍
        # 自己的监督写入把到期预留送进锁忙退避。其它 owner 仍可继续。
        future = getattr(supervisor, "future", None)
        if self.phase and future is not None and not future.done():
            return
        operations = (
            *((("watchdog", lambda page: supervisor.tick(now, page)),) if supervisor is not None else ()),
            ("asset", lambda page: _asset_phase(repo)),
            history if planner_repair else None,
            ("waiting", lambda page: _reconcile_waiting_page(service, page, retries=self.settle_retries, now=now)),
            ("cancel", lambda page: _retry_cancellations(service, page=page, retries=self.cancel_retries, now=now)),
            ("recover", lambda page: repo.recover_interrupted_executions(now=now, page=page)),
            ("due", lambda page: repo.reserve_due_runs(now=now, limit=limit, page=page)),
            ("event", lambda page: repo.reserve_event_runs(now=now, limit=limit, page=page)),
            ("dispatch", lambda page: _dispatch_queued_runs(service, now=now, limit=limit, page=page)),
            history,
            ("attention", lambda page: self._publish_pending_attention(service, page, now=now)),
            *((("notify", lambda page: notify()),) if notify is not None else ()),
        )
        discovery = witness = index = None
        known_empty = False
        with scheduler_tick_deadline(deadline):
            while self.phase < len(operations) and time.monotonic() < deadline:
                if idle:
                    # 有预算才移到原通知阶段；过期的空拍不能让下一拍跳过新工作。
                    self.phase = len(operations) - 1
                # 一轮中途可在规划线程和调度车道间交接。槽位不随调用方移动，未投递才在派发后补一次。
                stage = operations[self.phase]
                if stage is None or (stage is history and self._history_offered):
                    self.phase += 1
                    continue
                name, operation = stage
                retry_at, interval = self._phase_waits.get(name, (0.0, 0.0))
                if time.monotonic() < retry_at:
                    self.phase += 1
                    continue
                page = SchedulerTickPage(deadline, max(1, min(16, limit)), self.after.get(name))
                if name == "due":
                    page.due_scan_started_at = self._due_scan_started_at
                elif name == "dispatch":
                    page.recovery_pending = self.after.get("recover") is not None
                started = time.monotonic()
                result = None
                outcome = ""
                retrying = self._exhausted_phase == name
                self._exhausted_phase = None
                try:
                    skip = False
                    if (name in _DISCOVERY_PHASES and page.after is None and not retrying
                            and not interval and isinstance(repo, SchedulerRepository)):
                        if name == "waiting" and self._phase_index is not None and not (
                            self._phase_waits or self.cancel_retries or any(self.after.values())
                        ):
                            known_empty = self._phase_index.still_empty(
                                repo, witness, service.monitor_jitter_window_seconds, now,
                            )
                        if known_empty and name == "recover" and self._phase_index.recover:
                            # 同代运行没有等待、取消和派发候选。进程和历史仍须本拍现查。
                            known_empty = repo._local_runs_current(
                                self._phase_index.identity[0], self._phase_index.local_claims, now, page,
                            )
                        if not known_empty and (discovery is None or discovery is not repo._bounded_store_source):
                            discovery = repo._tick_store_source(asset_lock=False)
                            index = self._phase_index = _PhaseIndex.select(
                                discovery, service.monitor_jitter_window_seconds, self._phase_index,
                            )
                        page.discovery = discovery
                        skip = known_empty or (index is not None and not index.needs(name, now)
                                               and not (name == "cancel" and self.cancel_retries))
                        # 跨过到期点是新决策。等待对账期间另一写者可能已请求取消；
                        # 先让原取消阶段按当前代次推进，不能沿用等待前的判空或候选。
                        if name == "cancel" and index is not None and now >= index.due:
                            page.discovery = None
                            skip = False
                        # 排队期限到了也要恢复，不能因为从未写过历史而漏掉第一条超时。
                        if (not skip and name == "recover" and index is not None and not index.waiting
                                and now < index.queue_deadline):
                            skip = repo._tick_history_is_new()
                        if (not skip and name == "recover" and index is not None and not index.trusted
                                and discovery.committed_generation is not None and not index.cancel and index.local_claims):
                            skip = repo._local_runs_current(index.identity[0], index.local_claims, now, page)
                        if name == "recover" and not skip:
                            # 缺历史证明时冷读可能用完整片。不能把尚未开始的恢复页当作已检查。
                            _check_scheduler_write_budget(deadline)
                    elif name == "attention":
                        page.discovery = discovery
                    result = () if skip else operation(page)
                    if name == "watchdog":
                        witness = page.store_witness
                except SchedulerHistoryIndexPending:
                    # 历史下次推进持久位置，其余阶段仍能处理不依赖该证明的事实。
                    self.history_pending = True
                    outcome = "SCHEDULER_HISTORY_INDEX_PENDING"
                    self._phase_waits.pop(name, None)
                except ToolCancelled:
                    raise
                except SchedulerTickBudgetExhausted as exc:
                    outcome = exc.error_code
                    # 先给原阶段一个完整分片。连续耗尽则保留游标，下轮再试，
                    # 避免某一项维护一直挡在预留、派发和通知之前。
                    if retrying:
                        self.phase = (self.phase + 1) % len(operations)
                    else:
                        self._exhausted_phase = name
                    return
                except (AssetLockBusy, SchedulerStoreBusyError) as exc:
                    reason = getattr(exc, "error_code", None)
                    outcome = reason or "SCHEDULER_STORE_BUSY"
                    if reason == "SCHEDULER_STORE_CHANGED":
                        # 正常并发换代只回原事务重核；它不是锁竞争。
                        self._phase_waits.pop(name, None)
                    else:
                        delay = min(_PHASE_MAX_RETRY_SECONDS, max(1.0, interval * 2))
                        self._phase_waits[name] = (time.monotonic() + delay, delay)
                        self._log_held(name, exc, code="SCHEDULER_STORE_BUSY", retry_seconds=delay)
                except Exception as exc:
                    outcome = "SCHEDULER_PHASE_FAILED"
                    delay = min(_PHASE_MAX_RETRY_SECONDS, max(1.0, interval * 2))
                    self._phase_waits[name] = (time.monotonic() + delay, delay)
                    self._log_held(name, exc, code="SCHEDULER_PHASE_FAILED", retry_seconds=delay)
                    if isinstance(exc, SchedulerStateError) and exc.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED":
                        self._phase_waits.pop("asset", None)
                        self.phase = 0
                        return
                else:
                    self._phase_waits.pop(name, None)
                    self._held_log_at.pop(name, None)
                    if name == "history":
                        # 用尽时间的首片才续历史，避免重复交号。回填了一页但尚未补完，仍轮到派发。
                        pending = not result.get("complete", False)
                        page.resume_phase = (direct_history and pending and not self.history_pending
                                             and (result.get("deadline_exhausted") is True or page.expired()))
                        self.history_pending = pending
                    elif name == "dispatch":
                        ready_wake_ids.extend(result)
                    if page.resume_phase:
                        return
                finally:
                    self.after[name] = page.after
                    if page.attention_recheck_due:
                        self._attention_scan_after = 0.0
                    try:
                        self._note_latency(service, name, page, result, outcome, now=now, started=started)
                    except Exception:
                        # 观测不改变既有拍进度，也不能覆盖调度错误。
                        _LOGGER.debug("scheduler stage latency measurement unavailable", exc_info=True)
                if name == "history":
                    self._history_offered = True
                self.phase += 1
                if page.yield_after:
                    return
        if self.phase == len(operations):
            self.phase = 0
            if self.after.get("due") is None:
                self._due_scan_started_at = None
            if self.pending():
                return
            # 只用本轮已经读到的原账作证。中途让出、预算用尽、已准备但未挂接都不算空拍。
            source = repo._bounded_store_source if check is not None else None
            if not idle:
                self._record_idle_proof(service, repo)
                repo._release_tick_store_source()
            if check is not None and not ready_wake_ids and future is None:
                check.empty = idle or (source is not None and not source.store["runs"])

    def _publish_pending_attention(self, service, page, *, now=None):
        from ..conversation.background_delivery import held_notice_releases
        from .monitor_attention import notice_needs_rearm, rearm_notices, retryable_notices
        from .monitor_state import cancellation_pending

        # 只在原有有界扫描中消费请求。跨页期间收到的新请求留到下一轮。
        if page.after is None:
            request = self.attention_request
            if request is self._attention_seen and time.monotonic() < self._attention_scan_after:
                return
            if (request is self._attention_seen and not self.cancel_retries
                    and self._attention_empty_generation is not None
                    and self._attention_empty_generation == self._attention_start_generation
                    and self._idle_store_generation(service.repository) == self._attention_empty_generation):
                # 上次连暂扣的提醒也没有。独立请求、取消复查和账本换代都仍走原扫描。
                self._attention_scan_after = time.monotonic() + _ATTENTION_WAKE_SCAN_INTERVAL_SECONDS
                return
            page.after = _OrderedKeySweep(inputs=request)
        sweep = page.after
        repo = service.repository

        def load_jobs():
            store = repo._tick_store_view(page)
            source = getattr(repo, "_bounded_store_source", None)
            if (self._attention_start_generation is not None and source is not None and source.store is store
                    and source.generation == self._attention_start_generation):
                sweep.attention_generation = self._attention_start_generation
                if (not store.get("runs") and not store.get("stall_batch")
                        and not store.get("health_dispatch") and not store.get("health_due")):
                    sweep.retired_generation = self._attention_start_generation
            return store["jobs"].items()

        def attention_keys(job_id, raw):
            if (sweep.retired_generation is not None
                    and (sweep.retired_generation != self._retired_generation or len(self.cancel_retries) == 1)):
                if (not isinstance(raw, Mapping) or raw.get("status") != "deleted"
                        or raw.get("next_run_at") != 0 or raw.get("pending_rounds")
                        or raw.get("job_id") != job_id or raw.get("owner") != repo.owner
                        or cancellation_pending(raw) or repo._parse_job(raw)[0] is None):
                    sweep.retired_generation = None
                elif len(self.cancel_retries) == 1:
                    # Parsing above checked every receipt's run membership, cap and outcome time.
                    key, retry = next(iter(self.cancel_retries.items()))
                    check = raw.get("cancel_cleanup_checks", {}).get(key)
                    if (type(retry) is _CancelRetry and check and check.get("outcome") == "unknown"
                            and check.get("attempts") == retry.attempts):
                        sweep.reviewed_retry = key, retry
            return ((job_id,),) if retryable_notices(raw, include_held=True) else ()

        candidates = page.prepare_keys(load_jobs, attention_keys)
        if candidates is None:
            return
        if not candidates:
            page.complete_keys()
        else:
            if sweep.draft is None:
                sweep.draft = self._adapter_recovered(service) or sweep.inputs is not self._attention_seen
            force = sweep.draft
            jobs = repo._tick_store_view()["jobs"]
            for (job_id,) in page.consume_keys(candidates):
                raw = jobs.get(job_id)
                notices = retryable_notices(raw, include_held=True)
                if not notices:
                    continue
                job, _error = repo._parse_job(raw)
                if job is not None and job["job_id"] == job_id:
                    try:
                        agent = getattr(getattr(service, 'round_supervision', None), 'agent', None)
                        if agent is None and any(n.get('status') == 'held' for n in notices):
                            from .delivery_policy import _repository_delivery_agent
                            agent = _repository_delivery_agent(repo)
                        # 即使上一页错过版本 CAS，边沿仍可重核；新拒收有更晚的时间，不会被旧边沿重放。
                        releases = held_notice_releases(agent, job, notices, sweep.inputs) if agent is not None else {}
                        if releases or any(notice_needs_rearm(n, force=force) for n in notices):
                            job = repo.update_job_attention(
                                job_id, lambda current: rearm_notices(current, force=force, now=now, releases=releases),
                                expected_version=job['version'], now=now)
                        _AttentionWake(job_id).publish(service, job=job, now=now)
                    except SchedulerTickBudgetExhausted:
                        # 当前键仍由作业账本持有。续页从同批其它作业继续。
                        continue
        if page.after is None:
            self._attention_seen = sweep.inputs
            self._attention_empty_generation = sweep.attention_generation if sweep.draft is None else None
            self._retired_generation = sweep.retired_generation
            self._reviewed_retry = sweep.reviewed_retry if sweep.retired_generation is not None else None
            self._attention_scan_after = time.monotonic() + _ATTENTION_WAKE_SCAN_INTERVAL_SECONDS

    def _adapter_recovered(self, service):
        # 入站适配器在另一进程，只读共享健康快照，不构造适配器或探测网络。只发不收的通道没有"恢复连接"这回事。
        from ..delivery.registry import OUTBOUND_ONLY

        agent = getattr(getattr(service, 'round_supervision', None), 'agent', None)
        registry = getattr(agent, 'channel_registry', None)
        if registry is None:
            return False
        healthy = {row.name for row in registry.runtime_snapshot()
                   if row.health.state == 'healthy' and row.support != OUTBOUND_ONLY}
        previous, self._healthy_channels = self._healthy_channels, healthy
        return previous is not None and bool(healthy - previous)

    def _note_latency(self, service, phase, page, result, outcome, *, now, started):
        current = time.monotonic()
        elapsed = current - started
        pending = bool(outcome or page.after is not None or (phase == "history" and self.history_pending))
        first = self._latency_started.setdefault(phase, started) if pending else started
        if not pending:
            self._latency_started.pop(phase, None)
        run = page.trace_run
        if phase == "due" and result:
            run = max(result, key=lambda row: now - float(row["scheduled_for"]))
        repo = service.repository
        phase_wait = current - first
        age = phase_wait
        if run is not None:
            eligible = (float(run["scheduled_for"]) if phase == "due" else monitor_dispatch_after(
                run, owner_id=repo.owner["id"], window_seconds=service.monitor_jitter_window_seconds,
            ))
            age = now - eligible
        threshold = service.slow_transition_seconds()
        if max(age, elapsed, phase_wait) < threshold or current < self._latency_logged.get(phase, 0.0):
            return
        self._latency_logged[phase] = current + _PHASE_MAX_RETRY_SECONDS
        log_scheduler_latency(
            stage=page.trace_stage or ("reserve" if phase == "due" else phase),
            outcome=outcome or page.trace_outcome or ("continued" if pending else "completed"),
            age=age, elapsed=elapsed, phase_wait=phase_wait, threshold=threshold,
            owner=scheduler_due_owner_key(repo.due_owner), run=run,
            due_index=repo.due_index is not None,
        )

    def _log_held(self, phase, exc, *, code, retry_seconds):
        current = time.monotonic()
        reason = getattr(exc, "error_code", None) or getattr(exc, "reason_code", None) or code
        previous, next_log_at = self._held_log_at.get(phase, (None, 0.0))
        details = getattr(exc, "details", {})
        source = details.get("lock_kind") or details.get("source")
        if source is None and isinstance(exc, AssetLockBusy):
            source = "asset_root_gate"
        signature = (reason, type(exc).__name__, source)
        if signature == previous and current < next_log_at:
            return
        self._held_log_at[phase] = (signature, current + _PHASE_MAX_RETRY_SECONDS)
        _LOGGER.warning(
            "SCHEDULER_TICK_HELD phase=%s reason_code=%s error_type=%s source=%s next_retry_s=%.1f "
            "effect_outcome=recheck_persisted_state next_action=retry_phase_from_saved_progress",
            phase, reason, type(exc).__name__, source or "-", retry_seconds,
        )


@dataclass(frozen=True)
class _CancelRetry:
    requested_at: object
    attempted_at: float
    attempts: int
    delay: float
    # 退避到上限后系统结清时，旧执行可能仍在而已扣留过一次（下一次到上限的重试仍不齐即结清）。
    held: bool = False
    archived: bool = False
    unavailable: bool = False


@dataclass(frozen=True)
class _AttentionWake:
    job_id: str

    def publish(self, service, *, job=None, now=None):
        from .monitor_attention import (
            ATTENTION_DELIVERY_WAKE_FIELD,
            pending_attention_notices,
            pending_people_notices,
            record_notice_results,
        )
        from .service import _SCHEDULER_WAKE_REASON

        repo, store = service.repository, service.conversation_store
        try:
            if job is None:
                job = repo.get_job(self.job_id)
            clock = time.time() if now is None else now
            if pending_people_notices(job, now=clock):
                # 发给别人的消息在独立工位发送，不经过创建人的会话，也不占本次扫描。
                from .notice_reach import submit_people_notices

                submit_people_notices(service.round_supervision.agent, self.job_id)
            pending = pending_attention_notices(job, now=clock)
            if not pending:
                return
            creator_notices = [item for item in pending if item.get('event') == 'creator_pause']
            if creator_notices:
                pending = creator_notices
                from .thread_fallback import creator_pause_route
                destination = creator_pause_route(repo, store, job)
                thread = destination[0] if destination else None
            else:
                from ..conversation.background_delivery import (
                    _delivery_failure_routes,
                    attention_routes,
                )
                from .delivery_policy import _repository_delivery_agent

                agent = getattr(getattr(service, 'round_supervision', None), 'agent', None) or _repository_delivery_agent(repo)
                routes = (attention_routes(agent, job, decision=False)
                          if any(n['event'] != 'delivery_failed' for n in pending) else {})
                if any(n['event'] == 'delivery_failed' for n in pending):
                    routes.update(_delivery_failure_routes(agent, job))
                thread = next((dest[0] for dest in routes.values() if dest), None)
            if thread is not None:
                try:
                    store.wakes.raise_signal({
                        "thread_id": thread.thread_id,
                        "root_task_id": self.job_id,
                        "reason": _SCHEDULER_WAKE_REASON,
                        "urgency": "normal",
                        "dedupe_key": f"scheduler-attention:{self.job_id}",
                        "metadata": {ATTENTION_DELIVERY_WAKE_FIELD: True, "scheduler_job_id": self.job_id},
                    }, blocking=False)
                    return
                except KeyError:
                    # 发布前会话可能刚被删除，下一次扫描会重新核对原认证路由。
                    pass
            results = {notice["notice_id"]: "no_route" for notice in pending}
            repo.update_job_attention(self.job_id, lambda current: record_notice_results(current, results, now=clock),
                                      expected_version=job["version"], now=clock)
        except (BlockingIOError, SchedulerNotFoundError):
            # 作业账本仍持有待投递记录，当前页可继续处理其它作业。
            return
        except (SchedulerTickBudgetExhausted, ToolCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 - 单条提醒发布失败不回滚结清或阻塞其它作业。
            _LOGGER.warning("MONITOR_ATTENTION_NOTICE_DEFERRED job_id=%s error_type=%s "
                            "effect_outcome=recheck_persisted_state next_action=retry_pending_attention",
                            self.job_id, type(exc).__name__)


# LLM: 每条等待运行各自对账。拿到至少半个分片仍写不进（读事实超出本片）或报本条专属错误时，只给这一条记重试时刻和
#   SCHEDULER_SETTLEMENT_DEFERRED 异常日志并让出续点，同页其它运行与后续 due/dispatch 照常推进，退避期内不再占拍。
#   owner 级的锁忙、换代、历史待补、资产恢复、配额和取消仍按原阶段处理；过期仍未收口的由看门狗在维护工位按已提交事实修复。
# 函数用途: 调度拍 waiting 阶段：逐条有界结清已终结任务的等待运行。
def _reconcile_waiting_page(service, page, *, retries, now):
    from ..conversation.task_resources import dispatch_due
    from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS

    settled = []
    # 同页还挑出续租已到期的领取（未开工重派/结清、取消收口），仍按准确 ID 现读原行复核。
    current = float(time.time() if now is None else now)
    for run_id in service.repository.waiting_run_id_page(page, include=lambda row: dispatch_due(row, current)):
        retry = retries.get(run_id)
        if retry is not None and time.monotonic() < retry[1]:
            continue
        fair_share = page.deadline - time.monotonic() >= STORAGE_LANE_SLICE_MS / 2000.0
        try:
            result = service.reconcile_waiting_run(run_id, now=now, include_clock=False)
        except (ToolCancelled, AssetLockBusy, SchedulerStoreBusyError, SchedulerHistoryIndexPending,
                OwnerQuotaExceeded, OwnerQuotaUnavailable):
            raise
        except SchedulerTickBudgetExhausted as exc:
            pending = getattr(getattr(service, "_tick_progress", None), "deleted_write_retry", None)
            if not fair_share or (pending and pending.run_id == run_id):
                # 前面的运行用掉了本片：原阶段下一拍用整片从这一条续做。
                raise
            _defer_settlement(retries, run_id, exc)
            continue
        except SchedulerStateError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单条记录的读写错误只退避这一条，不挡同页其它运行
            _defer_settlement(retries, run_id, exc)
            continue
        retries.pop(run_id, None)
        if result is not None:
            settled.append(run_id)
            page.attention_recheck_due = True
    return settled


def _defer_settlement(retries, run_id, exc):
    attempts = retries.pop(run_id, (0, 0.0))[0] + 1
    if len(retries) >= _SETTLE_RETRY_TRACK_COUNT:
        retries.pop(next(iter(retries)))
    delay = min(_SETTLE_RETRY_MAX_SECONDS, _PHASE_MAX_RETRY_SECONDS * 2 ** min(attempts - 1, 8))
    retries[run_id] = (attempts, time.monotonic() + delay)
    _LOGGER.warning(
        "SCHEDULER_SETTLEMENT_DEFERRED run_ref=%s attempts=%d reason_code=%s next_retry_s=%.0f "
        "effect_outcome=not_started next_action=retry_this_run_after_backoff_watchdog_repairs_overdue",
        hashlib.sha256(run_id.encode()).hexdigest()[:16], attempts,
        getattr(exc, "error_code", None) or type(exc).__name__, delay,
    )


def _retry_cancellations(service, *, page=None, retries=None, now=None):
    from .control import capture_cancel_confirmation

    if service.cancellation_handler is None:
        return
    repo = service.repository
    if page is None:
        for run in repo.pending_cancellation_runs(include_review=False):
            if run.get("cancel_cleanup_confirmed") is not True and not _watchdog_owns_active_stop(run):
                facts = service.cancellation_handler(run)
                if isinstance(facts, dict) and facts.get('cleanup_in_flight'):
                    continue
                if run.get("status") in _TERMINAL_RUN_STATUSES:
                    settle = getattr(service, "cancel_settlement_handler", None)
                    if settle and isinstance(facts, dict) and facts.get('round_processes_confirmed') is True:
                        outcome = settle(run, attempts=1, held=False, processes_confirmed=True)
                        if proof := outcome.get('cleanup_proof'):
                            repo.record_cancel_cleanup(run['run_id'], confirmed=True, proof=proof)
                            continue
                    _record_archived_cancel_retry(repo, run)
        return
    if page.after is not None and page.after.draft is not None:
        if page.expired():
            page.resume_phase = True
            return
        draft = page.after.draft
        if isinstance(draft, _AttentionWake):
            # 已持久化的待投递记录负责补发；发布异常不应再占住取消续点。
            page.after.draft = None
            try:
                draft.publish(service, now=now)
            except SchedulerTickBudgetExhausted:
                page.attention_recheck_due = True
        else:
            repo.record_cancel_cleanup(draft.run["run_id"], confirmed=True, proof=draft)
            # 事务也可能因换代而拒绝旧回执。只催一次取证，绝不从返回值推定已经结案。
            if getattr(draft, "active", True) is False and isinstance(
                progress := getattr(service, "_tick_progress", None), SchedulerTickProgress,
            ):
                progress._cleanup_check_due = True
            page.after.draft = None
        page.examined = 1
        page.complete_keys()
        page.examined = 0
        if page.after is None or page.expired():
            return

    from ..settings.config import AgentConfig
    from ..subagents.cancellation import subagent_stop_retry_logging

    provider = service.cancel_retry_config_provider
    config = provider() if provider is not None else AgentConfig
    maximum = max(1.0, float(config.scheduler_cancel_retry_max_seconds))
    initial = min(maximum, max(1.0, float(config.orphan_supervision_interval_seconds)))
    # 退避只跟踪近期尝试，终态或已删除 run 的记录随时间有界退场。
    forget_before = time.monotonic() - 2 * maximum
    for _ in range(STORAGE_LANE_SLICE_ENTRIES):
        if not retries or next(iter(retries.values())).attempted_at > forget_before or page.expired():
            break
        retries.popitem(last=False)

    for run in repo.pending_cancellation_run_page(page):
        if page.expired():
            page.resume_phase = True
            return
        if _watchdog_owns_active_stop(run):
            continue
        run_id = run["run_id"]
        requested_at = run.get("cancel_requested_at")
        current = time.monotonic()
        previous = retries.get(run_id)
        archived = run.get("status") in _TERMINAL_RUN_STATUSES
        # 活动期查无任务的停止尝试不能让刚归档的同一轮再等一次退避。
        # 同阶段重试、已持有的资源和归档清理的人工复核上限仍沿用原规则。
        if previous is not None and (previous.requested_at != requested_at
                                     or (archived and previous.unavailable and not previous.archived
                                         and not previous.held
                                         and run.get("error_code") == "SCHEDULED_DELETED_JOB_TASK_ABSENT")):
            previous = None
        if previous is not None and current < previous.attempted_at + min(previous.delay, maximum):
            continue
        attempts = 1 if previous is None else previous.attempts + 1
        delay = initial if previous is None else min(maximum, previous.delay * 2)
        # 退避已到上限且非首试：缺权威旧宿主无法自行确认时只首次告警；waiting 轮次随后由调度自行结清（见下）。
        saturated = attempts > 1 and delay >= maximum
        held = previous is not None and previous.held
        with capture_cancel_confirmation() as receipts, subagent_stop_retry_logging(
                attempts=attempts, next_retry_s=delay, backoff_saturated=saturated):
            if page.expired():
                page.resume_phase = True
                return
            facts = None
            try:
                facts = service.cancellation_handler(run)
            finally:
                if not (isinstance(facts, dict) and facts.get('cleanup_in_flight')):
                    unavailable = (isinstance(facts, dict) and not archived and not held
                                   and run.get("status") == "waiting" and run.get("cancel_initiated_by") != "system"
                                   and facts.get("error_code") == "SCHEDULER_TASK_UNAVAILABLE")
                    retries[run_id] = _CancelRetry(requested_at, time.monotonic(), attempts, delay, held,
                                                   archived, unavailable)
                    retries.move_to_end(run_id)
        # 仍在同一次物理清理中，不把轮询计作一次失败重试，也不能提前签收。
        if isinstance(facts, dict) and facts.get('cleanup_in_flight'):
            continue
        # 退避到上限时复核等待轮次和仍有取消墓碑的归档轮次，后者只清墓碑。
        settle = getattr(service, "cancel_settlement_handler", None)
        processes_confirmed = isinstance(facts, dict) and facts.get('round_processes_confirmed') is True
        if (not receipts and (saturated or (archived and processes_confirmed))
                and settle is not None and (archived or run.get("status") == "waiting")):
            outcome = settle(run, attempts=attempts, held=held,
                             processes_confirmed=processes_confirmed)
            if cleanup := outcome.get("cleanup_proof"):
                receipts.append(cleanup)
            if outcome.get("settled"):
                # 等待轮已结清归档，这条停止退避已用完。归档墓碑下次访问即按新观察复核，
                # 不再空等一整个退避上限；owner 也不必为它常驻。
                retries.pop(run_id, None)
                if not outcome.get("job_deleted"):
                    # 本轮结清后，提醒走原会话车道投递，避免外部延迟耗尽调度写回预算。
                    page.after.draft = _AttentionWake(run["job_id"])
                page.resume_phase = True
                return
            if outcome.get("held"):
                retries[run_id] = replace(retries[run_id], held=True)
        if archived and not receipts:
            _record_archived_cancel_retry(repo, run)
        if receipts:
            retries.pop(run_id)
            page.after.draft = receipts[0]
            page.resume_phase = True
            return


def _watchdog_owns_active_stop(run):
    # 活动轮由看门狗结案，归档后的同一轮只由取消重试核验残留资源。
    return run.get('cancel_initiated_by') == 'system' and run.get('status') not in _TERMINAL_RUN_STATUSES


def _record_archived_cancel_retry(repo, run):
    check = repo.record_cancel_cleanup_check(run, retry=True)
    if check.get('outcome') == 'unknown':
        _LOGGER.warning(
            'SCHEDULER_ROUND_CLEANUP_REVIEW run_id=%s job_id=%s attempts=%d '
            'effect_outcome=unknown next_action=admin_chat_settle_stale_attempts',
            run['run_id'], run['job_id'], check['attempts'],
        )


# LLM: 管理员显式运维入口（runtime-stale-attempts / runtime_governance settle_stale_attempts）调用；调度退避到上限后的自行结清
#   （settle_unconfirmed_cancellation）复用同一组证明 _stale_cancellation_item。只处理超龄、取消意图已落盘而清理仍未确认的
#   waiting 运行与已归档墓碑：持久任务须已终态或缺失、执行 claim 无存活/未知、主执行账已终态、每个子代理已终态且无确认存活宿主。
#   身份不明的旧宿主如实写进结清回执，不改写成已退出；结清后沿原等待对账收口，不发信号、不重放工具。
# 函数用途: 列出（apply=True 时结清）取消清理长期未确认的定时运行，返回逐条事实与原因码。
def settle_stale_cancellations(agent, repository, *, older_than_seconds, apply, now=None):
    current = time.time() if now is None else float(now)
    service = getattr(agent, 'scheduler_service', None)
    return [_stale_cancellation_item(agent, repository, service, run, current=current,
                                     older_than_seconds=older_than_seconds, apply=apply)
            for run in repository.pending_cancellation_runs() if run.get('cancel_cleanup_confirmed') is not True]


def acknowledge_scheduler_cancellation(agent, repository, run, *, older_than_seconds):
    """跨 owner 入口只允许确认一条已限次结案的归档取消记录。"""
    return _stale_cancellation_item(agent, repository, agent, run, current=time.time(),
                                    older_than_seconds=older_than_seconds, apply=True, archived_only=True)


def _stale_cancellation_item(agent, repository, service, run, *, current, older_than_seconds, apply, archived_only=False, owner_restart=False):
    import math
    import sqlite3
    from collections import Counter

    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from ..subagents.cancellation import admin_stop_settlement_facts
    from .active_run_closeout import _task_execution_claim_live_or_unknown
    from .repository import (
        _CANCEL_CLEANUP_IDENTITY,
        SchedulerNotFoundError,
        cancel_cleanup_check,
        owner_stopped_round,
    )
    from .service import scheduler_terminal_status_for_task

    run_id = str(run['run_id'])
    stamps = [value for key in ('cancel_requested_at', 'updated_at', 'waiting_since', 'ended_at')
              if type(value := run.get(key)) in (int, float) and math.isfinite(value)]
    age = max(0.0, current - max(stamps, default=0.0))
    item = {'kind': 'scheduler_cancellation', 'run_id': run_id, 'job_id': str(run.get('job_id') or ''),
            'status': str(run.get('status') or ''), 'age_seconds': round(age, 3), 'eligible': False, 'settled': False}
    if age < older_than_seconds:
        return {**item, 'reason_code': 'OLDER_THAN_FILTER'}
    active = repository.get_active_run(run_id)
    if active is not None and not owner_restart and _watchdog_owns_active_stop(active):
        return {**item, 'reason_code': 'SCHEDULER_WATCHDOG_STOP_IN_PROGRESS'}
    if active is not None and (not (active.get('status') == 'waiting' or owner_restart and owner_stopped_round(active))
                               or any(active.get(key) != run.get(key) for key in _CANCEL_CLEANUP_IDENTITY)):
        return {**item, 'reason_code': 'SCHEDULER_RUN_NOT_WAITING'}
    review = None
    if active is None and run.get('status') in _TERMINAL_RUN_STATUSES:
        try:
            job = repository.get_job(run['job_id'], include_deleted=True)
        except SchedulerNotFoundError:
            return {**item, 'reason_code': 'SOURCE_CHANGED'}
        check = cancel_cleanup_check(job, run_id)
        if run_id in job.get('cancel_pending_run_ids', ()) and check.get('outcome') == 'unknown':
            review = check
    if archived_only and review is None:
        return {**item, 'reason_code': 'SCHEDULER_ROUND_CLEANUP_PENDING'}
    link, error = agent.conversation_store.tasks.load_report(run_id)
    if error:
        return {**item, 'reason_code': 'SCHEDULED_TASK_UNREADABLE'}
    if link is not None and (link.thread_id != run.get('thread_id') or scheduler_terminal_status_for_task(
            str(getattr(link, 'status', '') or '').strip().lower()) is None):
        return {**item, 'reason_code': 'SCHEDULED_TASK_ACTIVE'}
    from ..conversation.task_resources import dispatch_lane_exited

    # 只有车道仍在（或核不清且无已取消车道的退出证明）才算原轮还占着；执行证据缺失不拦本人重跑，也不拦到上限结清。
    if service is None or (not dispatch_lane_exited(service, run, now=current) if link is not None else
                           _task_execution_claim_live_or_unknown(service, run, task_missing=True)):
        return {**item, 'reason_code': 'SCHEDULER_CLAIM_LIVE_OR_UNKNOWN'}
    runtime = getattr(agent.subagents, 'runtime_db', None)
    try:
        main = runtime.main_agent_run_for_task(run_id) if runtime is not None else None
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return {**item, 'reason_code': 'MAIN_AUTHORITY_UNREADABLE'}
    if main is not None and main['status'] not in AGENT_RUN_TERMINAL_STATUSES:
        return {**item, 'reason_code': 'MAIN_AUTHORITY_ACTIVE'}
    try:
        children = agent.subagent_runs_for_request(run_id)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        return {**item, 'reason_code': 'CHILD_INDEX_UNAVAILABLE', 'error_type': type(exc).__name__}
    facts = [admin_stop_settlement_facts(agent.subagents, child) for child in children]
    blocked = next((row for row in facts if not row['eligible']), None)
    if blocked is not None:
        return {**item, 'children': len(facts), 'reason_code': blocked['reason_code'], 'child_run_id': blocked['run_id'],
                **({'alive_pids': blocked['alive_pids']} if blocked.get('alive_pids') else {})}
    unknown = sorted(row['run_id'] for row in facts if row['runner_exit'] == 'unknown')
    receipt = {'schema': 'scheduler-cancel-admin-settlement.v1', 'source': 'runtime-stale-attempts',
               'admin_authorized': True, 'settled_at': current, 'older_than_seconds': older_than_seconds,
               'cancel_requested_at': run.get('cancel_requested_at'), 'children': len(facts),
               'runner_exit_counts': dict(Counter(row['runner_exit'] for row in facts)),
               'unknown_runner_run_ids': unknown[:STORAGE_LANE_SLICE_ENTRIES]}
    item.update(eligible=True, reason_code='CANCEL_CLEANUP_SETTLEABLE', settlement=receipt)
    if review is not None:
        receipt.update(cleanup_outcome='unknown', stop_retry_attempts=review['attempts'])
        if review.get('admin_acknowledged_at'):
            receipt['settled_at'] = review['admin_acknowledged_at']
            return {**item, 'eligible': False, 'reason_code': 'SCHEDULER_ROUND_CLEANUP_ACKNOWLEDGED'}
        item.update(reason_code='SCHEDULER_ROUND_CLEANUP_REVIEW', next_action='admin_chat_settle_stale_attempts')
        if apply:
            acknowledged = repository.acknowledge_archived_cancel_cleanup(run_id, job_id=run['job_id'], expected_check=review)
            if not acknowledged:
                return {**item, 'settled': False, 'reason_code': 'SOURCE_CHANGED'}
            receipt.update(acknowledged)
            return {**item, 'settled': True}
    if not apply:
        return item
    if active is not None:
        if not repository.record_admin_cancel_settlement(run_id, expected=run, receipt=receipt):
            return {**item, 'reason_code': 'SOURCE_CHANGED'}
        service.reconcile_waiting_run(run_id)
        remaining = repository.get_active_run(run_id)
        # 墓碑在终态写入时随已确认取消一并撤下；缺任务记录的已删计划需等待对账再次确认后收口。
        return {**item, 'settled': True, 'status': str((remaining or {}).get('status') or 'terminal')}
    # 管理入口没有当前停止回执；原调度重试确认整轮资源后再清除墓碑。
    return {**item, 'eligible': False, 'reason_code': 'SCHEDULER_ROUND_CLEANUP_PENDING',
            'next_action': 'scheduler_retries_pending_resources'}


# LLM: 只由调度停止重试在退避到上限、本次重试仍未确认清理时调用（_retry_cancellations，TUI 与飞书 owner 同一路径），
#   与管理员显式结清共用 _stale_cancellation_item 的同一组证明。证明齐全即结清；旧执行可能仍在（任务仍 active、claim
#   存活或不明、主执行账未终态、子代理未终态或宿主确认存活、记录读不出）时只扣留一次——本次重试已沿原停止路径再发停止/升级，
#   下一次到上限的重试仍不齐也结清，作业不因一轮无限冻结。结清 = 原行同事务记终态 unknown + 结清回执（未确认/存活宿主事实留给
#   后台继续清理与管理员隔离清单）+ apply_attention 记未确认轮次并排一条提醒（/schedule settle）；不重做、不改子代理事实、不发信号。
#   计划已删除（含被删后重建替换）或已不存在时同样按同一上限结清，只留终态历史与结清回执，不发提醒、不碰替换它的新计划。
# 函数用途: 结清等待轮次，或为已归档轮次返回可提交的清理证明。
def settle_unconfirmed_cancellation(agent, repository, run, *, attempts, held, processes_confirmed, now=None):
    from .monitor_attention import CANCEL_UNCONFIRMED_CODE
    from .repository import SchedulerConflictError, SchedulerRunFinish

    current = time.time() if now is None else float(now)
    run_id = str(run['run_id'])
    item = _stale_cancellation_item(agent, repository, getattr(agent, 'scheduler_service', None), run,
                                    current=current, older_than_seconds=0.0, apply=False)
    if item['eligible'] and not processes_confirmed:
        item = {**item, 'eligible': False, 'reason_code': 'SCHEDULER_ROUND_CLEANUP_PENDING'}
    active = repository.get_active_run(run_id)
    if active is None and run.get('status') in _TERMINAL_RUN_STATUSES and item['eligible']:
        return {**item, 'cleanup_proof': SchedulerCancelCleanupProof(run, active=False)}
    if (active is None or active != run or active.get('status') != 'waiting' or not active.get('cancel_requested_at')
            or active.get('cancel_cleanup_confirmed') is True or item['reason_code'] == 'SCHEDULER_RUN_NOT_WAITING'):
        return {**item, 'settled': False}
    try:
        deleted = repository.get_job(item['job_id'], include_deleted=True).get('status') == 'deleted'
    except SchedulerNotFoundError:
        deleted = True
    if not item['eligible'] and not held:
        _LOGGER.warning(
            "SCHEDULER_CANCEL_SELF_HEAL_HELD run_id=%s job_id=%s reason_code=%s attempts=%d "
            "effect_outcome=not_started next_action=retry_stop_then_settle_as_uncertain_at_next_saturated_retry",
            run_id, item['job_id'], item['reason_code'], attempts,
        )
        return {**item, 'held': True}
    held_facts = {} if item['eligible'] else {
        'held_reason_code': item['reason_code'],
        **{key: item[key] for key in ('child_run_id', 'children', 'alive_pids', 'error_type') if key in item}}
    receipt = {**(item.get('settlement') or {}), 'schema': 'scheduler-cancel-self-heal.v1',
               'source': 'scheduler_stop_retry_saturated', 'admin_authorized': False, 'settled_by': 'system',
               'settled_at': current, 'stop_retry_attempts': attempts,
               'cancel_requested_at': active.get('cancel_requested_at'), **held_facts}
    try:
        terminal = repository.finish_waiting_run(run_id, SchedulerRunFinish(
            status='unknown', response=str(active.get('response') or ''),
            delivery_status=str(active.get('delivery_status') or ''),
            delivery_reason=str(active.get('delivery_reason') or ''), error_code=CANCEL_UNCONFIRMED_CODE,
            error_message='停止后执行进程或工具的退出一直无法确认；系统已结清这一轮，结果未确认，不会自动重做。',
            now=current, reexecutable=False), expected_waiting=active, cancel_settlement=receipt)
    except (SchedulerConflictError, SchedulerNotFoundError):
        return {**item, 'settled': False, 'reason_code': 'SOURCE_CHANGED'}
    _LOGGER.warning(
        "SCHEDULER_CANCEL_SELF_HEALED run_id=%s job_id=%s held_reason_code=%s attempts=%d "
        "effect_outcome=unknown next_action=user_decides_via_schedule_settle",
        run_id, item['job_id'], held_facts.get('held_reason_code', '-'), attempts,
    )
    return {**item, 'settled': True, 'status': str(terminal.get('status') or ''), 'settlement': receipt,
            'job_deleted': deleted}


# LLM: 原服务唯一入口委托到此；经queued_runs(exclude_active_lanes=True)按同job/rule车道筛选候选，job级准入在prepare/wake前原子提交。
# 函数用途: 把已就绪且无同车道冲突的原运行接入同一 Wake，并对已退代事件留下取消终态。
def enqueue_ready_runs(service, *, now=None, limit=32, cheap_checks=True):
    current = float(time.time() if now is None else now)
    # 2.3：只读快照不再恢复资产批量；本拍首个读取前由调度拍（写口）有界恢复崩溃遗留批量。
    recover_pending = getattr(service.repository, "recover_pending_asset_batch", None)
    if callable(recover_pending):  # 非资产根上的仓库替身没有资产批量可恢复
        recover_pending()
    _retry_cancellations(service)
    service.repository.recover_interrupted_executions(now=current)
    from ..conversation.task_resources import reconcile_direct_dispatches
    reconcile_direct_dispatches(service, now=current, limit=limit)
    service.repository.reserve_due_runs(now=current, limit=limit, cheap_checks=True)
    service.repository.reserve_event_runs(now=current, limit=limit)
    return _dispatch_queued_runs(service, now=current, limit=limit)


def _dispatch_queued_runs(service, *, now, limit, page=None):
    from ..conversation.task_resources import WAKE_MISSING_CODE, dispatch_wake
    from ..conversation.wake_poison import WAKE_STATUS_FAILED_PERMANENTLY
    from ..runtime_errors import WakeLocatorSourceUnreadableError
    from .monitor_attention import WAKE_QUARANTINED_CODE
    from .policy import queue_expired
    from .recovery import settle_unpublished, unadmitted_expiry
    from .service import _SCHEDULER_WAKE_REASON, _wake_metadata, is_scheduler_run_wake

    current = now
    wake_ids: list[str] = []
    unreadable = None
    if page is None:
        candidates = service.repository.queued_runs(
            now=current, limit=max(1, limit * 2), cheap_checks=True, exclude_active_lanes=True,
        )
    else:
        candidates = service.repository.dispatchable_run_page(page, now=current)
    for run in candidates:
        # 恢复页仍在核验历史或准备提交时，让出这一条，后面的独立车道照常派发。
        if page is not None and page.recovery_pending and unadmitted_expiry(run, current):
            continue
        wake_key = f"scheduler-run:{run['run_id']}"
        progress = page.after if page is not None else None
        if page is not None:
            page.trace_run, page.trace_stage, page.trace_outcome = run, progress.phase, "selected"
        failure = progress.failure if progress is not None else None
        skill_refs = progress.skill_refs if progress is not None else []
        if progress is None or progress.phase == "check":
            if monitor_dispatch_after(run, owner_id=service.repository.owner['id'],
                                      window_seconds=service.monitor_jitter_window_seconds) > current:
                continue
            if not service.repository.event_run_is_current(run):
                failure = "EVENT_SOURCE_RETIRED", "cancelled"
            else:
                try:
                    wake, missing = dispatch_wake(service.conversation_store.storage, run, wake_key)
                except WakeLocatorSourceUnreadableError as exc:
                    # 只让出本轮候选。保留原预约和同车道占用，下一轮仍按原回执核实。
                    unreadable = exc
                    if page is not None:
                        page.trace_outcome = exc.error_code
                    _LOGGER.warning(
                        "%s run_id=%s source=%s effect_outcome=queued next_action=check_wake_source",
                        exc.error_code, run["run_id"], exc,
                    )
                    continue
                if wake is not None and (not is_scheduler_run_wake(wake)
                                         or wake.metadata["scheduler_job_id"] != run["job_id"]):
                    wake = None
                if missing:
                    failure = WAKE_MISSING_CODE, "failed"
                elif wake is not None and wake.status == WAKE_STATUS_FAILED_PERMANENTLY:
                    failure = WAKE_QUARANTINED_CODE, "unknown" if run.get("started_at") else "failed"
                elif queue_expired(run, current):
                    failure = "SCHEDULER_QUEUE_EXPIRED", "skipped"
                else:
                    skill_refs, skill_error = service.resolve_skill_references(run)
                    if skill_error:
                        failure = skill_error, "failed"
                    elif (page is not None and wake is not None and wake.status == "pending"
                          and wake.wake_signal_id == run.get("wake_signal_id")):
                        wake_ids.append(wake.wake_signal_id)
                        page.trace_outcome = 'wake_already_pending'
                        continue
                    elif wake is not None or run.get("started_at"):
                        # 恢复时复用原唤醒的选择，停用和激活代次仍在前面复核。
                        skill_refs = (wake.metadata.get("scheduler_skill_refs", []) if wake is not None
                                      else run.get("skill_refs", []))
            if progress is not None:
                progress.phase, progress.failure = "admit", failure
                progress.skill_refs = skill_refs
        if page is not None and page.expired():
            page.resume_phase = True
            break
        guard = {"expected_queued": run} if progress is not None else {}
        preparing = False
        try:
            if failure is not None:
                if progress is not None and progress.phase == "settle":
                    if not settle_unpublished(service, page, run, now=current):
                        page.resume_phase = True
                        break
                    page.attention_recheck_due = True
                    continue
                code, status = failure
                lost_wake = code in (WAKE_QUARANTINED_CODE, WAKE_MISSING_CODE)
                if lost_wake:
                    guard["expected_queued"] = run
                settled = service._fail_without_execution(run, code, now=current, status=status, **guard)
                if lost_wake and settled is not None:
                    if page is None:
                        _AttentionWake(run["job_id"]).publish(service)
                    else:
                        page.attention_recheck_due = True
                continue
            if progress is None or progress.phase == "admit":
                if page is not None:
                    page.trace_stage, page.trace_outcome = "admit", "attempted"
                    guard["progress"] = progress
                admitted = service.repository.admit_run_dispatch(str(run["run_id"]), now=current, **guard)
                if admitted is None:
                    if page is not None:
                        page.trace_outcome = "declined"
                    continue
                if page is not None:
                    page.trace_outcome = "reserved"
                if progress is None:
                    run = admitted
                else:
                    run = progress.prepared = admitted.run
                    progress.phase, progress.job = "prepare", admitted.job
                    if page.expired():
                        page.resume_phase = True
                        break

            if progress is None or progress.phase == "prepare":
                from .execution import prepare_execution

                guard = {"admitted_job": progress.job, "page": page} if progress is not None else {}
                preparing = True
                prepared = prepare_execution(service, run, now=current, **guard)
                preparing = False
                if page is not None and page.resume_phase:
                    break
                if prepared is None:
                    continue
                run = prepared
                if progress is not None:
                    progress.prepared = run
                signal = service.conversation_store.wakes.raise_signal(
                    {
                        "thread_id": str(run["thread_id"]),
                        # 定时执行本身是后台工作的唯一根任务。
                        "root_task_id": str(run["run_id"]),
                        "urgency": "normal",
                        "reason": _SCHEDULER_WAKE_REASON,
                        "summary": f"Scheduled job is ready: {run['name']}",
                        "dedupe_key": wake_key,
                        "metadata": _wake_metadata({**run, "skill_refs": skill_refs}),
                        "now": current,
                    }
                )
                wake_id = str(getattr(signal, "wake_signal_id", "") or "")
                if progress is not None:
                    # 先保留原去重唤醒编号，下拍从原账本挂接点继续。
                    progress.phase, progress.wake_id = "attach", wake_id
                    if page.expired():
                        page.resume_phase = True
                        break
            else:
                wake_id = progress.wake_id

            if page is not None:
                page.trace_stage, page.trace_outcome = "attach", "attempted"
            service.repository.attach_wake_signal(str(run["run_id"]), wake_id)
            if page is not None:
                page.trace_outcome = "wake_attach_returned" if wake_id else "wake_identity_empty"
            if wake_id:
                wake_ids.append(wake_id)
        except SchedulerHistoryIndexPending:
            # 原件未证实的旧预约仍在账本。只让出其车道，不能让堆首挡住已能独立核验的新预约。
            if progress is None:
                raise
            if len(progress.queued) == 1 and not wake_ids:
                page.after = None  # 下轮从当前原账取候选，包括旧快照形成后才预留的行。
                raise
            page.trace_outcome = "SCHEDULER_HISTORY_INDEX_PENDING"
        except (KeyError, SchedulerNotFoundError):
            # 显式通知兜底已在prepare_execution经认证目标解析；其余缺失仍失败，不猜源线程。
            from ..conversation.task_resources import _no_execution
            from .monitor_attention import THREAD_UNAVAILABLE_CODE, reports_to_chat

            if failure is not None:
                raise
            if (preparing and progress is not None and not run.get("wake_signal_id")
                    and dispatch_wake(service.conversation_store.storage, run, wake_key) == (None, False)
                    and not run.get("dispatch_admitted") and _no_execution(run)
                    and service.conversation_store.tasks.load_report(run["run_id"]) == (None, None)):
                progress.phase = "settle"
                progress.failure = THREAD_UNAVAILABLE_CODE, "failed"
                progress.preparation = _OrderedKeySweep()
                page.resume_phase = True
                break
            guard = {"expected_queued": run} if progress is not None else {}
            settled = service._fail_without_execution(run, THREAD_UNAVAILABLE_CODE, now=current, **guard)
            if settled is not None and reports_to_chat(run):
                if page is None:
                    _AttentionWake(run["job_id"]).publish(service, now=current)
                else:
                    page.attention_recheck_due = True
        except ValueError:
            if failure is not None or run.get('event_source') is None:
                raise
            guard = {"expected_queued": run} if progress is not None else {}
            service._fail_without_execution(run, 'EVENT_SOURCE_RETIRED', now=current, status='cancelled', **guard)
    if unreadable is not None and not wake_ids and (page is None or page.after is None):
        raise unreadable
    return wake_ids
