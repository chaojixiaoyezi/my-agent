"""在原调度事务内完成中断的派发结算、死亡恢复和旧终态迁移。"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


# LLM: 启动复用旧来源迁移与原 scheduler 恢复，不代结 RuntimeDB attempt，也不把来源缺证据猜成当前 actor。
# 函数用途: 组合根准备旧调度账本，使服务第一次读取就有准确归属和已死运行结算。
def prepare_repository(repository, conversation_store, *, now: float):
    from ..assets import AssetLockBusy
    from ..user_space.owner_quota import OwnerQuotaUnavailable
    from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS
    from .creator_migration import migrate_monitor_creators
    from .dispatch import SchedulerTickPage, SchedulerTickProgress
    from .repository import (
        SchedulerHistoryIndexPending,
        SchedulerStateError,
        scheduler_tick_deadline,
    )

    progress = SchedulerTickProgress()
    page = None
    try:
        migrate_monitor_creators(repository, conversation_store, now=now)
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
        page = SchedulerTickPage(deadline, 16)
        with scheduler_tick_deadline(deadline):
            repository.recover_interrupted_executions(now=now, page=page)
        if page.after is None:
            repository._release_tick_store_source()
    except SchedulerHistoryIndexPending:
        progress.history_pending = True
    except (SchedulerStateError, OwnerQuotaUnavailable, AssetLockBusy) as exc:
        logging.getLogger(__name__).warning(
            "SCHEDULER_STARTUP_MIGRATION_DEFERRED phase=prepare error=%s code=%s",
            type(exc).__name__, getattr(exc, "error_code", "") or getattr(exc, "reason_code", "") or "-",
        )
    finally:
        if page is not None:
            progress.after["recover"] = page.after
    return progress


_UNSTARTED_MESSAGE = "scheduled run failed before model execution"


# 函数用途: 排队失败和分片恢复都给出相同的原聊天错误和下一步。
def _unstarted_message(run, code):
    from .monitor_attention import ORIGIN_UNAVAILABLE_TEXT, THREAD_UNAVAILABLE_CODE, reports_to_chat

    if code == THREAD_UNAVAILABLE_CODE and reports_to_chat(run):
        return ORIGIN_UNAVAILABLE_TEXT
    return _UNSTARTED_MESSAGE


# LLM: 开始前失败仍先领取原 claim 再关闭精确 TaskLink，终态只走原 repository CAS；不能代替已开跑死亡的 unknown。
# 函数用途: 结算排队过期或执行准备失败，释放原任务车道，不新建或重放工作。
def fail_unstarted(service, run: dict, error_code: str, *, now: float, status: str, expected_queued=None) -> dict | None:
    from ..conversation.task_resources import WAKE_MISSING_CODE
    from .execution import close_unstarted_task
    from .monitor_attention import WAKE_QUARANTINED_CODE
    from .repository import SchedulerRunFinish

    claimed = service.repository.claim_run(
        str(run.get("run_id") or ""), lease_seconds=30, now=now, expected_queued=expected_queued,
    )
    if claimed is None:
        return None
    close_unstarted_task(service, claimed, now=now)
    message = _unstarted_message(claimed, error_code)
    if error_code in (WAKE_QUARANTINED_CODE, WAKE_MISSING_CODE):
        message = "本轮唤醒已隔离，执行尚未开始。" if status == "failed" else "本轮唤醒已隔离，原执行结果无法确认。"
        if error_code == WAKE_MISSING_CODE:
            message = "已发出的唤醒丢失，本轮未开工，已结束。"
        if not claimed.get("started_at") and service.task_run_closeout is not None:
            service.task_run_closeout(run["run_id"])
    return service.repository.finish_run(str(run["run_id"]), str(claimed.get("claim_id") or ""),
        SchedulerRunFinish(status=status, error_code=error_code, error_message=message,
                           failure_stage="dispatch" if error_code == WAKE_MISSING_CODE else "",
                           reexecutable=False if status == "unknown" or error_code == WAKE_MISSING_CODE else None, now=now))


# LLM: 预检查只省掉无候选时的写锁；最终死亡判定、claim 和终态记录都在原事务中重读。
# 函数用途: 判断是否有过期领取或旧终态需要复核，不仅凭过期就认为执行者已经死亡。
def recovery_candidates(store: dict, current: float) -> bool:
    for raw in store["runs"].values():
        if not isinstance(raw, dict):
            continue
        if raw.get("status") == "unknown":
            return True
        if unadmitted_expiry(raw, current):
            return True
        if raw.get("status") not in {"claimed", "running"}:
            continue
        try:
            if float(raw.get("claim_expires_at") or 0) <= current:
                return True
        except (TypeError, ValueError):
            continue
    return False


# 保留最新一条匹配 owner/run/job/thread/claim epoch 的合法回执。
def existing_terminals(
    repository,
    runs: Mapping[str, dict] | Iterable[dict],
) -> dict[str, dict]:
    run_items = runs.values() if isinstance(runs, Mapping) else runs
    by_id: dict[str, dict] = {}
    for run in run_items:
        run_id = run.get("run_id")
        if isinstance(run_id, str) and run_id:
            by_id[run_id] = run
    if not by_id:
        return {}
    def matches(terminal: dict) -> bool:
        run = by_id[str(terminal["run_id"])]
        return terminal.get("claim_epoch", 0) == run.get("claim_epoch", 0) and all(
            terminal.get(key) == run.get(key) for key in ("owner", "run_id", "job_id", "thread_id")
        )

    return repository._locate_history_terminals_unlocked(by_id, matches, allow_missing=True)


# LLM: 保留单条查询兼容入口，复用批量定位与身份核验。
# 函数用途: 读取本次恢复候选已落下的历史回执，保留已确认的 done/failed 等终态。
def existing_terminal(repository, run: dict) -> dict | None:
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    return existing_terminals(repository, (run,)).get(run_id)


def _repository_owner_home(repository):
    owner_home = getattr(getattr(repository, "quota_enforcer", None), "owner_root", None)
    root = getattr(repository, "root", None)
    if owner_home is not None and root is not None and owner_home == root and root.parts[-2:] == ("data", "scheduler"):
        return root.parent.parent
    return owner_home


# LLM: 终态共用 repository 的原落账入口；保存死亡原因和原 claim 引用，不伪造业务成功或额外对外回复。
# 函数用途: 将已死的 running 或旧 unknown 记录写入历史并从活动账本移出。
def settle_dead_run(
    repository,
    store: dict,
    run: dict,
    *,
    current: float,
    terminal_by_run: Mapping[str, dict] | None = None,
    late_ids: set[str] | None = None,
) -> dict:
    from .repository import SchedulerRunFinish, _terminal_run_payload

    terminal = (
        existing_terminal(repository, run)
        if terminal_by_run is None
        else terminal_by_run.get(str(run.get("run_id") or ""))
    )
    if terminal is None:
        ended = float(run.get("ended_at") or current)
        legacy = run["status"] == "unknown"
        code = str(run.get("error_code") or "SCHEDULER_RUN_OUTCOME_UNKNOWN") if legacy else "SCHEDULER_RUNNER_DIED"
        message = str(run.get("error_message") or "原执行结果未知；只归档记录，不自动重做。") if legacy else "执行者已死亡，已开工操作的结果未知；不会自动重做。"
        terminal = _terminal_run_payload(repository._with_notice_outcomes(store["jobs"], run), SchedulerRunFinish(status="unknown",
            response=str(run.get("response") or ""), delivery_status=str(run.get("delivery_status") or ""),
            delivery_reason=str(run.get("delivery_reason") or ""), error_code=code,
            error_message=message, now=ended), now=ended)
        terminal["recovered_claim_id"] = str(run.get("claim_id") or "")
    late = repository._record_terminal_unlocked(store, run, terminal, now=float(terminal.get("ended_at") or current))
    # 旧 unknown 也可能是尚未开工就排队过期。仅将本次结算命中的编号带到事务外，不重放历史。
    if late and late_ids is not None:
        late_ids.add(terminal["run_id"])
    return terminal


@dataclass
class _RecoveryBatch:
    source: object
    runs: Mapping
    history: tuple | None = None
    prefix: tuple | None = None


@dataclass
class _RecoveryObservation:
    source: object
    run: dict
    legacy_unknown: bool
    history: tuple
    ready: bool = False
    store: dict | None = None
    records: list | None = None
    late_ids: set[str] | None = None
    patch: object = None
    encoding: object = None
    append_proof: tuple | None = None
    rebased: bool = False
    rebase_pending: bool = False


def _live_local_claim(batch, key, current):
    if batch is None or key in batch.history[1]:
        return False
    run = batch.runs.get(key)
    return (isinstance(run, Mapping) and run.get("status") in ("claimed", "running")
            and run.get("runner_pid") == os.getpid() and type(run.get("claim_expires_at")) in (int, float)
            and run["claim_expires_at"] > current)


def recover_run_page(repository, *, current, page):
    """逐键保留完成的读取、进程观察与编码，再原子核验并结算。"""
    from .repository import SchedulerTickBudgetExhausted

    if page.expired():
        return []
    candidates = page.prepare_keys(
        lambda: repository._tick_store_view(page)["runs"].items(),
        lambda key, row: (key,),
    )
    if candidates is None:
        return []
    if not candidates:
        page.complete_keys()
        return []
    recovered = []
    sweep = page.after
    prepared = None
    while candidates and not page.expired():
        try:
            key = candidates[0]
            # 只复用同页本机活租约的观察。可能做死亡恢复的行、续片和提交后仍先重查历史。
            if sweep.draft is None and (prepared is not sweep.inputs or not _live_local_claim(prepared, key, current)):
                if not _prepare_recovery_batch(repository, page, candidates):
                    break
                prepared = sweep.inputs
            completed, changed = _recover_key(repository, key, current, page)
        except SchedulerTickBudgetExhausted:
            break
        if not completed:
            break
        page.examined = 1
        page.complete_keys()
        if changed:
            prepared = None
            recovered.append(key)
        page.examined = 0
    if not candidates:
        sweep.inputs = None
    return recovered


def _prepare_recovery_batch(repository, page, candidates):
    from .event_effects import _history_file_stamp
    from .repository import SchedulerHistoryIndexPending

    sweep = page.after
    batch = sweep.inputs
    stamp = _history_file_stamp(repository.history_path)
    if batch is not None and batch.history is not None and batch.history[0] == stamp:
        return True
    if batch is None or batch.history is not None:
        # 这一页已读过的原账只供观察。提交前仍由 _recover_key 在原写锁下核代次、历史和续租。
        source = repository._tick_discovery_source(page, asset_lock=True)
        selected = {key: source.store["runs"].get(key) for key in candidates}
        claims = {
            key: str(row.get("claim_id") or "") for key, row in selected.items()
            if isinstance(row, Mapping) and row.get("status") in {"claimed", "running"}
        }
        runs = _read_recovery_claims(repository, selected, claims, deadline=page.deadline) if claims else selected
        batch = sweep.inputs = _RecoveryBatch(source, runs)
    if page.expired():
        return False
    # 上一页已经从规范历史证明不存在的运行，无需每拍再开 SQLite；原账、历史或索引换代即失效。
    from .repository import _STORE_PROJECTION_MAX_ROWS_COUNT
    proof = repository._history_maintenance_complete
    reusable = (stamp is not None and proof is not None and time.monotonic() < proof[1]
                and repository._history_index.planning_stamp(repository._tick_history_info()) == proof[0])
    identity = (batch.source.generation, stamp, proof) if reusable else None
    previous = repository._recovery_history_absent
    known = previous[1] if identity is not None and previous and previous[0] == identity else frozenset()
    unchecked = [key for key in candidates if key not in known]
    if batch.prefix and not reusable and not repository._advance_recovery_prefix(batch, deadline=page.deadline):
        return False
    try:
        terminals = (repository._history_terminal_runs({"runs": batch.runs}, run_ids=unchecked) if unchecked else {})
    except SchedulerHistoryIndexPending:
        if batch.prefix is None:
            repository._advance_recovery_prefix(batch, deadline=page.deadline)
        raise
    if _history_file_stamp(repository.history_path) != stamp:
        return False
    if reusable and unchecked and repository._history_index.maintenance_stamp() == proof[0]:
        # 单个 owner 复用原投影的行数上限；超限丢弃旧证明，下一次按规范来源重查。
        fresh = frozenset(key for key in unchecked if key not in terminals)
        retained = known | fresh
        repository._recovery_history_absent = (identity, retained if len(retained) <= _STORE_PROJECTION_MAX_ROWS_COUNT else fresh)
    batch.history = stamp, terminals
    return not page.expired()


def _read_recovery_claims(repository, runs, claim_ids, *, deadline):
    from .due_index import SchedulerDueIndexError
    from .repository import (
        SchedulerStateError,
        SchedulerStoreBusyError,
        _check_scheduler_write_budget,
        _sqlite_lock_contended,
    )

    try:
        return repository._claim_clock.apply_selected_renewals(runs, claim_ids, deadline=deadline)
    except (OSError, sqlite3.Error, SchedulerDueIndexError) as exc:
        _check_scheduler_write_budget(deadline)
        if _sqlite_lock_contended(exc):
            raise SchedulerStoreBusyError(
                "调度续租时钟繁忙，本次恢复尚未开始。",
                error_code="SCHEDULER_STORE_BUSY",
                details={"lock_kind": "claim_clock_sqlite", "effect_outcome": "not_started",
                         "next_action": "保留当前恢复续点，等续租时钟可读后重试。"},
            ) from exc
        raise SchedulerStateError(
            f"续租时钟不可读取（{type(exc).__name__}）",
            error_code="SCHEDULER_CLAIM_CLOCK_READ_FAILED",
            details={"sqlite_error": getattr(exc, "sqlite_errorname", None),
                     "effect_outcome": "not_started",
                     "next_action": "核对 owner 的调度续租时钟文件和 SQLite 可用性后再查"},
        ) from exc


def settle_unpublished(service, page, run, *, now):
    """准备阶段已证明失败，但还没有交付唤醒。直接沿恢复页提交，避免写出没有接手者的中间领取。"""
    from .dispatch import SchedulerTickPage

    repo = service.repository
    key = run["run_id"]
    part = SchedulerTickPage(page.deadline, 1, page.after.preparation)
    if part.after.draft is None:
        if not _prepare_recovery_batch(repo, part, [key]):
            return False
        batch = part.after.inputs
        if repo._parse_run(batch.runs.get(key))[0] != run:
            return True
        observation = part.after.draft = _RecoveryObservation(batch.source, run, False, batch.history)
        _observe_recovery(repo, observation, key, now, failure=page.after.failure)
    completed, _changed = _recover_key(repo, key, now, part)
    return completed


def _recover_key(repository, key, current, page):
    from .event_effects import _history_file_stamp
    from .repository import (
        SchedulerHistoryIndexPending,
        SchedulerStoreBusyError,
    )

    sweep = page.after
    observation = sweep.draft
    if observation is None:
        batch = sweep.inputs
        raw = batch.runs.get(key)
        legacy_unknown = isinstance(raw, Mapping) and raw.get("status") == "unknown"
        run, _error = repository._parse_run(raw, terminal=legacy_unknown)
        if run is None or run["run_id"] != key:
            return True, False
        observation = sweep.draft = _RecoveryObservation(batch.source, run, legacy_unknown, batch.history)
    if not observation.ready and not page.expired():
        _observe_recovery(repository, observation, key, current)
    if not observation.ready:
        return False, False
    if observation.store is None:
        sweep.draft = None
        return True, False
    try:
        if observation.patch is None and not page.expired():
            observation.patch = observation.source.patch(observation.store, {observation.run["job_id"]})
        if not page.expired() and not observation.rebased:
            latest = repository._prepare_tick_rebase(
                observation.source, observation.patch, needed=observation.rebase_pending,
            )
            if latest is not None:
                observation.source, observation.store = latest
                observation.encoding = None
                observation.rebased = True
        if observation.encoding is None and not page.expired():
            observation.encoding = repository._encode_store_write(observation.store)
        if observation.records and observation.append_proof is None and not page.expired():
            observation.append_proof = repository._prove_new_history_rows(observation.records)
        if page.expired():
            return False, False
        with repository._owned_store_write() as admission:
            source = repository._current_tick_write_source(
                observation.source, allow_reload=observation.rebased,
            )
            if source is None:
                observation.rebase_pending = True
                return False, False
            store, encoding = observation.store, observation.encoding
            if source is not observation.source:
                store = observation.patch.rebase(observation.source, source)
            if _history_file_stamp(repository.history_path) != observation.history[0]:
                raise SchedulerHistoryIndexPending()
            if observation.run["status"] in {"claimed", "running"}:
                runs = {key: source.store["runs"].get(key)}
                claims = {key: observation.run["claim_id"]}
                latest = _read_recovery_claims(repository, runs, claims, deadline=page.deadline)[key]
                parsed, _error = repository._parse_run(latest)
                if parsed != observation.run:
                    # 同代续租仍优先，保留本键并按当前领取重新观察。
                    sweep.draft = None
                    sweep.inputs = None
                    return False, False
            if source is not observation.source:
                encoding = repository._encode_store_write(store)
            if page.expired():
                return False, False
            committed = repository._write_store_unlocked(
                store, admission, history_records=observation.records,
                prepared=encoding, history_proof=observation.append_proof, due_deadline=page.deadline,
            )
    except SchedulerHistoryIndexPending:
        if _history_file_stamp(repository.history_path) != observation.history[0]:
            sweep.draft = None
            sweep.inputs = None
        raise
    except SchedulerStoreBusyError as exc:
        if exc.error_code == "SCHEDULER_STORE_CHANGED":
            sweep.draft = None
            sweep.inputs = None
        raise
    sweep.draft = None
    if observation.late_ids and committed:
        _publish_recovered_pickups(repository, observation.late_ids, committed)
    return True, True


def _publish_recovered_pickups(repository, late_ids, committed):
    for row in committed:
        if row["run_id"] in late_ids:
            repository._publish_pickup_lag(row["ended_at"])


def unadmitted_expiry(run, current):
    """未准入也未开工的排队行可在原恢复事务直接结清，无须先领取再等待下一次恢复。"""
    from ..conversation.task_resources import _no_execution
    from .repository import _has_dispatch

    deadline = run.get("queue_deadline_at")
    return (run.get("status") == "queued" and type(deadline) in (int, float) and 0 < deadline <= current
            and not run.get("claim_id") and not run.get("dispatch_retired")
            and not _has_dispatch(run) and _no_execution(run))


def _recovery_transition(repository, store, run, current):
    from ..conversation.task_resources import _unstarted
    from .due_index import _positive_timestamp
    from .policy import queue_expired
    from .repository import (
        SchedulerRunFinish,
        _claim_matches,
        _has_dispatch,
        _resolve_expired_claim,
        _terminal_run_payload,
    )

    # fail_unstarted 两次提交间中断时没有 wake 会接手。只补结未准入、
    # 未续租且已能判定结果的原领取，保持派发时订阅退代优先于排队超时的顺序。
    claimed = _positive_timestamp(run.get("claimed_at"))
    queued = unadmitted_expiry(run, current)
    if queued or (
        _unstarted(run) and not _has_dispatch(run)
        and _claim_matches(run, run.get("claim_id"))
        and 0 < claimed == run.get("updated_at")
        and claimed < _positive_timestamp(run.get("claim_expires_at")) <= current
    ):
        if run.get("event_source") is not None and not repository._event_source_current_in_store(store, run):
            status, code = "cancelled", "EVENT_SOURCE_RETIRED"
        elif queued or queue_expired(run, claimed):
            status, code = "skipped", "SCHEDULER_QUEUE_EXPIRED"
        else:
            return _resolve_expired_claim(run, current)
        result = SchedulerRunFinish(status=status, error_code=code, error_message=_UNSTARTED_MESSAGE, now=current)
        return _terminal_run_payload(run, result, now=current)
    resolved = _resolve_expired_claim(run, current)
    if resolved is not None and resolved["status"] == "unknown":
        return resolve_dead_round(repository, store, run, now=current)
    return resolved


# LLM: 交接资格沿用普通重启的口径（_restart_handoff_run_safe）；效果只认执行账：启动过又没有回执的操作、未稳定的资源仍是未知，
#   声明只读的脚本没有外部效果，按失败结清后可以再跑。有回执的操作必须在本轮工具索引里有准确记录，下一次执行才看得到它们。
#   执行账正忙时抛 SchedulerStoreBusyError，由调度阶段按原退避再看，不据此下结论。
# 函数用途: 原进程已证实死亡的已开工轮次怎么收：原轮回到队列重来、按已有记录结束，或者结果未知。
def resolve_dead_round(repository, store, run, *, now: float) -> dict:
    from ..runtime_db.recovery_guard import (
        RUNTIME_WRITE_BUSY_TIMEOUT_MS,
        is_transient_sqlite_busy_error,
    )
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import runtime_db_path
    from .monitor_attention import ROUND_CUT_OFF_REASON
    from .repository import (
        SchedulerRunFinish,
        SchedulerStoreBusyError,
        _queued_after_dead_runner,
        _terminal_run_payload,
        _unknown_after_dead_runner,
    )

    unknown = _unknown_after_dead_runner(run, now=now)
    home = _repository_owner_home(repository)
    # 原口径不交接正在跑的脚本轮；这里由下面的执行账逐项核对，所以只取其余条件。
    if (home is None or not runtime_db_path(home).is_file()
            or not repository._restart_handoff_run_safe(store, {**run, "status": "claimed"})):
        return unknown
    run_id = run["run_id"]
    try:
        script = _interrupted_read_only_script(home, run)
        repo = RuntimeRepository(runtime_db_path(home), existing_only=True,
                                 existing_write_busy_timeout_ms=RUNTIME_WRITE_BUSY_TIMEOUT_MS)
        finished = repo.finished_round_operations(run_id, interrupted_read_only=script)
        result = repo.recover_recorded_active_turn_attempt(
            task_id=run_id, run_id=run_id, operator="scheduler-dead-round",
            recorded_operation_facts=finished if script or not finished else _next_attempt_records(repository, run_id))
        if result["status"] == "absent":
            # 查不到记录：账是在这一轮开工之后才换新的，就不知道它做过什么；否则是真的还没开始。
            uncertain = (run.get("started_at") or 0.0) < repo.records_since()
        else:
            uncertain = (result["status"] not in {"recovered", "not_required"}
                         or repo.attempt_has_uncertain_operation_effects(result["attempt_id"]))
        if not uncertain:
            repo.hand_round_back(run_id)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        if isinstance(exc, BlockingIOError) or is_transient_sqlite_busy_error(exc):
            raise SchedulerStoreBusyError(
                "执行账正忙，这一轮的去留下一拍再看。", error_code="SCHEDULER_STORE_BUSY",
                details={"lock_kind": "runtime_db_sqlite", "effect_outcome": "not_started",
                         "next_action": "保留原运行记录，执行账可读后重新核对。"}) from exc
        # 账坏了就证明不了没有效果：这一轮照结果未知收口，不挡住本户其它轮次。
        logging.getLogger(__name__).warning("SCHEDULER_DEAD_ROUND_UNREADABLE run=%s error_type=%s", run_id, type(exc).__name__)
        return unknown
    if result.get("reason") == "operation_record_incomplete":
        # 做完的工具带不进下一次执行：重来就可能再做一遍，所以按已记录的事实结束，并告诉创建人一句。
        done = "、".join(sorted({row["operation_type"] for row in finished.values()}))
        return _terminal_run_payload(repository._with_notice_outcomes(store["jobs"], run), SchedulerRunFinish(
            status="done", delivery_status="suppressed", delivery_reason=ROUND_CUT_OFF_REASON, reexecutable=False,
            response=f"服务重启打断了这一轮。打断前已经做完 {done}，没做完的部分不会补做", now=now), now=now)
    if uncertain:
        return unknown
    again = _queued_after_dead_runner(run, now=now)
    if (run.get("pre_script_observation") or {}).get("status") == "started":
        # 先跑脚本没有启动过、或只读：重来时从脚本开始。已经跑完的不再跑，同一次调用取回它的回执和输出。
        del again["pre_script_observation"]
    return again


def _interrupted_read_only_script(home, run) -> str:
    """执行中被打断、并且声明只读的脚本操作名；没有这样的脚本时是空串。"""
    from ..assets import asset_root_lock_held
    from ..assets.script_effects import script_effects
    from ..assets.script_store import ScriptStore

    target = run.get("target_start") or {}
    if target.get("phase") == "started":
        return target["operation"] if target["effects"] == "read_only" else ""
    if (run.get("pre_script_observation") or {}).get("status") != "started":
        return ""
    if asset_root_lock_held(home):
        # 手动恢复在账本写锁内裁决，脚本库要取的正是同一把资产根锁，再取会把自己锁死；查不了就按结果未知收口。
        return ""
    return "scripts" if script_effects(ScriptStore(home).get_script(run["pre_script"])) == "read_only" else ""


def _next_attempt_records(repository, run_id) -> dict:
    """本轮工具索引里下一次执行会带给模型的操作（与 conversation.runtime 的续跑携带读同一份索引）。"""
    from pathlib import Path

    from ..memory_archive.compact_tool_output_refs import carried_tool_call_records

    link = repository.conversation_store.tasks.load(run_id) if repository.conversation_store is not None else None
    if link is None or not link.task_path:
        return {}
    return {row["operation_id"]: {"status": row["tool_operation_status"], "operation_type": row["tool"]}
            for row in carried_tool_call_records(Path(link.task_path) / "work", {"conversation_request_id": run_id})
            if "operation_id" in row}


def _record_unstarted(repository, store, run, terminal, late_ids):
    if repository._record_terminal_unlocked(store, run, terminal, now=terminal["ended_at"]):
        late_ids.add(terminal["run_id"])
    return terminal


def _observe_recovery(repository, observation, key, current, *, failure=None):
    from .repository import SchedulerRunFinish, _terminal_run_payload

    run = observation.run
    terminals = observation.history[1]
    terminal = terminals.get(key)
    resolved = None
    if terminal is None and failure is not None:
        code, status = failure
        result = SchedulerRunFinish(status=status, error_code=code, error_message=_unstarted_message(run, code), now=current)
        resolved = _terminal_run_payload(run, result, now=current)
    elif terminal is None and not observation.legacy_unknown:
        resolved = _recovery_transition(repository, observation.source.store, run, current)
    observation.ready = True
    if terminal is None and not observation.legacy_unknown and (resolved is None or resolved is run):
        return
    store = observation.store = observation.source.editable_rows()
    observation.records = []
    if terminal is not None:
        if observation.legacy_unknown:
            settle_dead_run(repository, store, run, current=current, terminal_by_run=terminals)
        else:
            repository._apply_history_terminal_unlocked(store, key, terminal)
    elif observation.legacy_unknown or resolved["status"] == "unknown":
        observation.late_ids = set()
        observation.records = [settle_dead_run(repository, store, run, current=current, terminal_by_run={},
                                               late_ids=observation.late_ids)]
    elif resolved["status"] in ("skipped", "cancelled", "failed", "done"):
        observation.late_ids = set()
        observation.records = [_record_unstarted(repository, store, run, resolved, observation.late_ids)]
    else:
        store["runs"][key] = resolved


def recover_runs(repository, *, current: float, job_id: str = '', expected_version: int | None = None) -> list[str]:
    from .repository import _TERMINAL_RUN_STATUSES

    if not job_id and not recovery_candidates(repository._store_snapshot(), current):
        return []
    recovered = []
    with repository._mutation_scope() as (store, admission):
        if job_id:
            repository._require_mutable_job(store, job_id, expected_version)
        selected = {key: row for key, row in store['runs'].items()
            if not job_id or isinstance(row, dict) and row.get('job_id') == job_id}
        changes = {}
        for identifier, raw in selected.items():
            if isinstance(raw, dict) and raw.get("status") == "unknown":
                terminal, _error = repository._parse_run(raw, terminal=True)
                if terminal is not None and terminal["run_id"] == identifier:
                    changes[identifier] = terminal
                continue
            run, _error = repository._parse_run(raw)
            if run is None or run["run_id"] != identifier:
                continue
            resolved = _recovery_transition(repository, store, run, current)
            if resolved is not None and resolved is not run:
                changes[identifier] = resolved
        terminal_inputs = {
            identifier: dict(store["runs"][identifier])
            for identifier, resolved in changes.items()
            if resolved["status"] in _TERMINAL_RUN_STATUSES
        }
        terminal_by_run = (
            existing_terminals(repository, terminal_inputs.values())
            if terminal_inputs
            else {}
        )
        history = []
        late_ids = set()
        for identifier, resolved in changes.items():
            if resolved["status"] == "unknown":
                history.append(
                    settle_dead_run(
                        repository,
                        store,
                        terminal_inputs[identifier],
                        current=current,
                        terminal_by_run=terminal_by_run, late_ids=late_ids,
                    )
                )
            elif identifier in terminal_inputs:
                if identifier in terminal_by_run:
                    repository._apply_history_terminal_unlocked(store, identifier, terminal_by_run[identifier])
                else:
                    history.append(_record_unstarted(repository, store, terminal_inputs[identifier], resolved, late_ids))
            else:
                store["runs"][identifier] = resolved
            recovered.append(identifier)
        if recovered:
            committed = repository._write_store_unlocked(store, admission, history_records=history)
    if recovered:
        if late_ids and committed:
            _publish_recovered_pickups(repository, late_ids, committed)
        logging.getLogger(__name__).info("定时运行崩溃恢复完成", extra={"event": "scheduler_run_recovery",
            "owner": dict(repository.owner), "recovered_run_ids": recovered,
            "terminal_statuses": {str(row["run_id"]): row["status"] for row in history}})
    return recovered
