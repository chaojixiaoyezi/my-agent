# 模块用途: 在原Gateway短事务内更新策展状态，撤权或退出后不得推进游标或释放租约。
from __future__ import annotations

"""Memory Curator 每 owner 的 durable request、cursor 和 lease 仓库。"""

# LLM: Gateway 内存 tick 不是运行权威；所有触发、租约和成功游标必须先后写同一个 state.json。
#   同主机租约未过期时，只有持有者已确定死亡才可提前接管，其余不确定情况等 expires_at。
# 模块用途: 在多线程/多进程下保证同一 owner 同时最多一个 Curator 提交。
# 恢复接管与普通 acquire 共用锁内领取；不得以发现阶段的快照替代最终 state 重读。

import hashlib
import json
import os
import socket
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from ..common.process_identity import linux_process_exited
from ..gateway_parts.daemon_metadata import build_process_identity, process_identity_is_live
from .candidate_models import normalize_iso_time, utc_now_iso
from .curator_models import (
    CURATOR_TRIGGER_REASONS,
    MemoryCuratorState,
    curator_failure_retry_seconds,
    merge_conflict_pins,
)

# LLM: 隔离失败退避冷却: 同 error_class 在此窗口内跳过重复隔离尝试(复用上次失败
# 审计, 不新增行), 期满才再试一条新审计——防 quarantine 长期失败时 run_log 无限刷屏。
_QUARANTINE_BACKOFF_SECONDS = 300


# LLM: 损坏 state 不能被空默认覆盖，否则会丢增量游标并全量重放历史。
# 类用途: 向维护器和 CLI 暴露稳定的 Curator state 损坏错误。
class CuratorStateCorruptError(RuntimeError):
    # LLM: error_class 是结构化分类(unreadable/schema_invalid/lease_*/quarantined),
    # 调用方据此隔离取证,禁止按 message 文本做自然语言匹配。
    def __init__(self, message: str, *, error_class: str = "unreadable") -> None:
        super().__init__(message)
        self.error_class = error_class


# LLM: lease 丢失表示另一进程已接管；旧运行不得继续提交或推进 cursor。
# 类用途: 区分 provider/Schema 失败和并发接管。
class CuratorLeaseLostError(RuntimeError):
    pass


# LLM: 同一提交绑定游标/计数与租约；retain_lease 只由仍要晋升的 Curator 设置，普通提交仍释放。
# 类用途: 表示批次成功事实；可保留原租约供晋升尾段使用，避免迁移在尾段插入。
@dataclass(frozen=True)
class CuratorSuccessCommit:
    lease_id: str
    run_id: str
    reason: str
    per_thread_cursors: dict[str, str]
    last_processed_audit_event_id: str
    processed_messages: int
    processed_audit_events: int
    candidate_count: int
    daily_event_count: int
    last_daily_finalize_date: str = ""
    committed_at: str = ""
    retain_lease: bool = False
    pending_local_dates: list[dict[str, object]] | None = None
    checked_threads: str = ""


# LLM: 只携带领取参数，不携带旧 state；整批恢复方必须持规范 state 锁再调用锁内领取。
# 类用途: 将一次租约领取的原因、配置、期限和回放时间绑定成不可变请求。
@dataclass(frozen=True)
class CuratorLeaseRequest:
    reason: str
    config_revision: str
    lease_seconds: int
    now: datetime | None = None
    purpose: str = "extract"
    first_enable_after: float = 0.0
    finalize_timezone: str = ""
    finalize_hour: int | None = None
    finalize_window: int = 0


# LLM: StateStore 只管理机器状态，不读取对话、不调用模型、不写候选或 daily。
# 类用途: 对 memory/curator/state.json 做原子读改写。
class MemoryCuratorStateStore:
    # LLM: 构造器只绑定规范 state 路径；缺失状态的初始化由 load 合同统一处理。
    # 函数用途: 初始化当前 owner 的 Curator durable state 仓库。
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.runtime_repository = None
        self._legacy_compact_cursors = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # LLM: 读取缺失文件返回初始 state；已存在但损坏必须 fail closed。
    # 函数用途: 获取当前 Curator 状态快照。
    def load(self) -> MemoryCuratorState:
        with locked_json_path(self.path):
            return self._load_unlocked()

    # LLM: Every request advances its reason generation so a same-reason trigger arriving under
    # an active lease cannot be consumed by the older run; output idempotency remains ledger-based.
    # 函数用途: 耐久登记 pre-compact/close/turn/admin 等请求，并区分租约期间到达的同类新触发。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def request(self, reason: str, *, requested_at: str = "") -> MemoryCuratorState:
        normalized_reason = _reason(reason)
        now = normalize_iso_time(requested_at, default=utc_now_iso(), allow_empty=False)
        with locked_json_path(self.path):
            current = self._load_unlocked()
            reasons = list(current.pending_reasons)
            if normalized_reason not in reasons:
                reasons.append(normalized_reason)
            generations = dict(current.pending_reason_generations)
            generations[normalized_reason] = generations.get(normalized_reason, 0) + 1
            updated = replace(
                current,
                pending_reasons=reasons,
                pending_reason_generations=generations,
                pending_requested_at=now,
            )
            self._write_unlocked(updated)
            return updated

    # 函数用途: 复用权威状态锁签收空日终。新请求和租约优先，不写提取游标、运行时间或额度。
    @classmethod
    def settle_idle(cls, home, *, config, timezone_name, now, commit):
        from .curator_idle import idle_window, policy_enabled

        try:
            window = idle_window(home, config, timezone_name, now)
            if window is None:
                return None
            expected, date, deadline = window
            if not date:
                return deadline
            path = home / "memory/curator/state.json"

            # 函数用途: 对照本次看到的完整状态，避免后到的空检查覆盖任何一代成功或失败。
            def advance():
                if path.resolve(strict=True) != path:
                    return False
                with locked_json_path(path):
                    if path.resolve(strict=True) != path or path.stat().st_nlink != 1:
                        return False
                    store = cls(path)
                    current = store.restart_lease_snapshot()
                    if current != expected or not policy_enabled(home):
                        return False
                    store._write_unlocked(replace(current, last_daily_finalize_date=date))
                    return True

            return deadline if commit(advance) else None
        except (CuratorStateCorruptError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            # keep: 出错时不推进调度期限，仍由原策展服务处理损坏和恢复。
            return None

    def defer_dispatch(self, expected, *, revision, config, now):
        """在原状态锁内签收未准入的那一代，不能覆盖后来到达的请求、租约或成功。"""
        if not revision or not expected.pending_reasons or expected.active_lease:
            return None
        config_revision = config.revision()
        with locked_json_path(self.path):
            current = self._load_unlocked()
            if current != expected:
                return None
            previous = current.dispatch_retry
            attempt = 1
            if previous and previous["revision"] == revision and previous["config"] == config_revision:
                if now < previous["until"] <= now + 3600:
                    return previous["until"]
                attempt = min(3, previous["attempt"] + 1)
            delay = curator_failure_retry_seconds("", 300, consecutive_failures=attempt)
            retry = {"revision": revision, "config": config_revision, "attempt": attempt, "until": now + delay}
            # 第一次准入就冻结可见窗口；等到模型恢复时再算，会跳过退避前本应采集的消息。
            initial = first_enable_state(current, now - config.interval_seconds)
            self._write_unlocked(replace(initial, dispatch_retry=retry))
            return retry["until"]

    def record_compact_scan(self, stamp: str, *, expected: str) -> MemoryCuratorState:
        with locked_json_path(self.path):
            current = self._load_unlocked()
            if current.compact_scan_stamp != expected or expected == stamp:
                return current
            updated = replace(current, compact_scan_stamp=stamp)
            self._write_unlocked(updated)
            return updated

    def bind_compact_repository(self, repository) -> None:
        if repository is None:
            return
        self.runtime_repository = repository
        if repository.curator_compact_migration_position() < 0 or not self.path.exists():
            return
        try:
            # The legacy map is loaded once per owner instance during migration.
            self._legacy_compact_cursors = self.load().compact_consumption_cursors
        except CuratorStateCorruptError:
            self._legacy_compact_cursors = None

    def compact_cursor(self, thread_id, *, state=None):
        repository = self.runtime_repository
        if repository is None:
            current = state if state is not None else self.load()
            return current.compact_consumption_cursors.get(thread_id, {})
        cursor = repository.curator_compact_cursor(thread_id)
        if cursor is not None:
            return cursor
        legacy_cursors = state.compact_consumption_cursors if state is not None else self._legacy_compact_cursors
        if legacy_cursors is None:
            raise CuratorStateCorruptError("Cannot seed compact cursor until the legacy state is recovered")
        legacy = legacy_cursors.get(thread_id)
        if legacy is None:
            return {}
        repository.migrate_curator_compact_cursors(((thread_id, legacy),))
        return repository.curator_compact_cursor(thread_id) or {}

    def migrate_compact_cursors(self, state, *, limit):
        repository = self.runtime_repository
        if repository is None:
            return state
        with locked_json_path(self.path):
            position = repository.curator_compact_migration_position()
            if position < 0 and not state.compact_consumption_cursors:
                self._legacy_compact_cursors = {}
                return state
            current = self._load_unlocked()
            legacy = current.compact_consumption_cursors
            if position >= 0:
                page = tuple(islice(legacy.items(), position, position + limit))
                finished = position + len(page) >= len(legacy)
                repository.migrate_curator_compact_cursors(
                    page, position=position, advance=-1 if finished else position + len(page),
                )
                if not finished:
                    return current
            if legacy:
                current = replace(current, compact_consumption_cursors={})
                self._write_unlocked(current)
            self._legacy_compact_cursors = {}
            return current

    def include_compact_wake(self, state):
        repository = self.runtime_repository
        if repository is None:
            return state
        generation = repository.curator_compact_wake_generation()
        if generation <= state.compact_wake_generation:
            return state
        pending, generations = _bump_pending_reason(state, "pre_compact")
        return replace(state, compact_wake_generation=generation, pending_reasons=pending,
                       pending_reason_generations=generations, pending_requested_at=utc_now_iso())

    def claim_compact_work(self, thread_id, expected, cursor, *, wake: bool) -> MemoryCuratorState | None:
        """Commit consumption and any durable wake in the same transaction."""
        if self.runtime_repository is not None:
            self.runtime_repository.claim_curator_compact_cursor(thread_id, expected, cursor, wake=wake)
            return None
        with locked_json_path(self.path):
            current = self._load_unlocked()
            if current.compact_consumption_cursors.get(thread_id, {}) != expected:
                return current
            fields = {"compact_consumption_cursors": {**current.compact_consumption_cursors, thread_id: cursor}}
            if wake:
                pending, generations = _bump_pending_reason(current, "pre_compact")
                fields.update(pending_reasons=pending, pending_reason_generations=generations,
                              pending_requested_at=utc_now_iso())
            updated = replace(current, **fields)
            self._write_unlocked(updated)
            return updated

    # LLM: 普通调用方自行持 state 锁；恢复方已持全部目标锁时走同一锁内领取实现，不嵌套 flock。
    # 函数用途: 原子获取后台策展租约并固定请求代次，仍保留既有独立领取接口。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def acquire(
        self,
        *,
        reason: str,
        config_revision: str,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> tuple[MemoryCuratorState, dict[str, object]] | None:
        request = CuratorLeaseRequest(reason, config_revision, lease_seconds, now)
        with locked_json_path(self.path):
            return self._acquire_unlocked(request)

    # LLM: 调用方必须已持 state 锁；在恢复/清理之后重新读权威状态，不能复用锁前的租约判断。
    # 函数用途: 在完整接管临界区末尾写新租约；活租约冲突时不改文件。
    def _acquire_unlocked(self, request: CuratorLeaseRequest):
        state = self._load_unlocked()
        updated = _leased_state(state, request)
        if updated is None:
            return None
        self._write_unlocked(updated)
        return updated, updated.active_lease

    # LLM: 每个多文件提交前必须重新核对 lease_id，不能只相信启动时的内存对象。
    # 函数用途: 断言当前运行仍拥有 owner 策展租约。
    def assert_lease(self, lease_id: str) -> MemoryCuratorState:
        state = self.load()
        if str(state.active_lease.get("lease_id") or "") != str(lease_id or ""):
            raise CuratorLeaseLostError("memory curator lease is no longer owned by this run")
        return state

    def advance_candidate_scan(self, lease_id, cursor):
        """原租约下只更新可重建选源续点，不推进消息消费或授权晋升。"""
        with locked_json_path(self.path):
            state = self._load_unlocked()
            _require_lease(state, lease_id)
            if state.candidate_scan_cursor != cursor:
                self._write_unlocked(replace(state, candidate_scan_cursor=cursor))

    # LLM: 与 advance_candidate_scan 同一短锁和租约核对；只原地改有界置顶清单，不推进游标、不碰其它字段。
    # 函数用途: 在当前租约下增删冲突置顶目标，返回写后的清单（无变化不落盘）。
    def update_conflict_pins(self, lease_id, *, add=(), remove=()) -> tuple[str, ...]:
        with locked_json_path(self.path):
            state = self._load_unlocked()
            _require_lease(state, lease_id)
            pins = merge_conflict_pins(state.conflict_pin_ids, add=list(add), remove=list(remove))
            if pins != state.conflict_pin_ids:
                self._write_unlocked(replace(state, conflict_pin_ids=pins))
            return tuple(pins)

    # LLM: 只有 daily/candidate/run audit 全部成功后调用；这里是 cursor 唯一推进点。
    # 函数用途: 原子提交成功游标、累计计数并释放 lease。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def commit_success(self, commit: CuratorSuccessCommit) -> MemoryCuratorState:
        with locked_json_path(self.path):
            return self._commit_success_unlocked(commit)

    # LLM: Only the multi-file committer may call this while it already holds the state path
    # lock; ordinary callers use commit_success to preserve locking.
    # 函数用途: 在外层事务锁内写入成功 state，作为整个 Curator 批次的最终提交标记。
    def _commit_success_unlocked(
        self,
        commit: CuratorSuccessCommit,
    ) -> MemoryCuratorState:
        current = self._load_unlocked()
        updated = build_success_state(current, commit)
        self._write_unlocked(updated)
        return updated

    # LLM: 失败释放 lease 但保留 pending reasons 和旧 cursor，保证之后安全重试不漏经历。
    # 函数用途: 记录稳定失败码和失败时间。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def commit_failure(
        self,
        *,
        lease_id: str,
        failure_code: str,
        now: str = "",
        date_work=None,
        previous_date_work=None,
        detach_range: bool = False,
        failure_revision: str = "",
    ) -> MemoryCuratorState:
        failed_at = normalize_iso_time(now, default=utc_now_iso(), allow_empty=False)
        with locked_json_path(self.path):
            current = self._load_unlocked()
            _require_lease(current, lease_id)
            next_failures = max(0, int(getattr(current, "consecutive_failures", 0) or 0)) + 1
            fields = {}
            if date_work is not None:
                rows = [item for item in current.pending_local_dates if item != previous_date_work]
                fields["pending_local_dates"] = [*rows, date_work]
                if detach_range:
                    source = date_work["source_range"]
                    fields["per_thread_cursors"] = {**current.per_thread_cursors, **source["messages"]}
                    fields["last_processed_audit_event_id"] = source["audit"] or current.last_processed_audit_event_id
            updated = replace(
                current,
                **fields,
                last_failure_at=failed_at,
                last_failure_code=str(failure_code or "CURATOR_FAILED").strip(),
                consecutive_failures=next_failures,
                dispatch_retry=({"revision": failure_revision, "config": current.config_revision,
                                 "attempt": 0, "until": 0} if failure_revision and current.config_revision else {}),
                active_lease={},
            )
            self._write_unlocked(updated)
            return updated

    # LLM: read hook 便于测试注入，生产读取仍走同一严格 parser。
    # 函数用途: 在持锁临界区读取 state。
    def _load_unlocked(self) -> MemoryCuratorState:
        return self.include_compact_wake(self.restart_lease_snapshot())

    def restart_lease_snapshot(self) -> MemoryCuratorState:
        """读取原原子状态与隔离标记，避免排空观察占用写锁；调用方不得用快照签发租约。"""
        # LLM: 损坏隔离哨兵存在时 fail-closed：load/request/acquire/commit 全部拒行,
        # 绝不写空 state、不接管 lease、不推进 cursor,等待人工恢复。
        if self._sentinel_path().exists():
            raise CuratorStateCorruptError(
                "memory curator state is quarantined, awaiting manual recovery",
                error_class="quarantined",
            )
        report = read_json_object_report(self.path, context="memory_curator.state")
        if report.load_error:
            raise CuratorStateCorruptError(
                "memory curator state is unreadable", error_class="unreadable"
            )
        try:
            state = MemoryCuratorState.from_dict(report.payload)
        except ValueError as exc:
            raise CuratorStateCorruptError(
                "memory curator state failed schema validation", error_class="schema_invalid"
            ) from exc
        return state

    # LLM: 损坏 state 被原子 rename 到 quarantine/ 并写哨兵; 原文件保留为不可变副本
    # (含 cursor/lease/pending), 人工恢复可从副本取回权威游标, 绝不自动从头重跑。
    # 顺序: 先写哨兵再 rename —— 哨兵写失败时原文件未动; rename 失败时哨兵已存在,
    # 后续调用凭哨兵补做隔离, 状态机闭合, 无「已隔离但文件未移」的死角。
    # 函数用途: 原子隔离损坏 state.json 并登记哨兵; 已隔离返回 None(不重复执行)。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def quarantine_corrupt(
        self,
        *,
        error_class: str,
        now: str = "",
    ) -> dict[str, object] | None:
        backoff = self._backoff_path()
        try:
            result = self._quarantine_corrupt_unlocked(error_class=error_class, now=now)
            backoff.unlink(missing_ok=True)  # 隔离成功: 清除失败退避(环境已恢复)
            return result
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            # 隔离写失败: 记录退避事实, 冷却窗口内不再重复尝试(防 run_log 无限刷屏)。
            try:
                attempt_count = _quarantine_attempt_count(backoff)
                self.record_quarantine_backoff(
                    error_class, now=now, attempt_count=attempt_count
                )
            except BoundedCallExitUnconfirmedError:
                raise
            except Exception:  # noqa: BLE001 退避留痕失败不掩盖原始隔离错误
                pass
            raise

    def _quarantine_corrupt_unlocked(
        self,
        *,
        error_class: str,
        now: str = "",
    ) -> dict[str, object] | None:
        sentinel = self._sentinel_path()
        if sentinel.exists() and not self.path.exists():
            return None  # 已完成隔离
        if not sentinel.exists() and not self.path.exists():
            return None  # 缺失初始状态, 非损坏场景
        if sentinel.exists() and self.path.exists():
            # 哨兵先于 rename 写入、rename 未完成: 凭哨兵记录的路径补做隔离。
            payload = _read_sentinel_payload(sentinel)
            target = self.path.parent / str(payload.get("quarantine_path") or "")
            if target == self.path or self.path.parent not in target.parents:
                raise CuratorStateCorruptError(
                    "memory curator quarantine marker has an invalid target",
                    error_class="quarantine_marker_invalid",
                )
            if target.exists():
                raise CuratorStateCorruptError(
                    "memory curator quarantine target already exists",
                    error_class="quarantine_target_exists",
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.path, target)
            return payload
        quarantined_at = normalize_iso_time(now, default=utc_now_iso(), allow_empty=False)
        original_sha256 = _sha256_file(self.path)
        stamp = quarantined_at.replace(":", "-").replace("+00:00", "Z").replace("+0000", "Z")
        quarantine_dir = self.path.parent / "quarantine"
        target = quarantine_dir / f"state-{stamp}-{original_sha256[:8]}.json"
        payload: dict[str, object] = {
            "schema": "memory-curator-corrupt-sentinel.v1",
            "original_path": self.path.name,
            "quarantine_path": str(target.relative_to(self.path.parent)),
            "original_sha256": original_sha256,
            "quarantined_at": quarantined_at,
            "error_class": error_class,
            "recovery": "manual",
        }
        write_json_file_atomic_unlocked(sentinel, payload, sort_keys=True)
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        os.replace(self.path, target)
        return payload

    # LLM: 哨兵是唯一「已隔离」权威; 重复 run 凭它幂等, 不重复隔离、不伪造自愈。
    # 函数用途: 返回损坏隔离哨兵元数据; 未隔离返回 None。
    def corrupt_evidence(self) -> dict[str, object] | None:
        sentinel = self._sentinel_path()
        if not sentinel.exists():
            return None
        return _read_sentinel_payload(sentinel)

    # LLM: 恢复是运维显式动作: 先原子写回重建 state, 再删哨兵(最后一步)。
    # 删哨兵失败时哨兵仍在 → 下次恢复幂等重试; 哨兵已不在 → 拒绝重复执行。
    # 函数用途: 在人工恢复校验通过后, 原子落回恢复 state 并移除隔离哨兵。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def restore_after_recovery(
        self,
        state: MemoryCuratorState,
        *,
        sentinel_evidence: dict[str, object],
    ) -> MemoryCuratorState:
        with locked_json_path(self.path):
            if not self._sentinel_path().exists():
                raise CuratorStateCorruptError(
                    "no quarantine marker: nothing to recover",
                    error_class="recover_noop",
                )
            current = _read_sentinel_payload(self._sentinel_path())
            if current.get("original_sha256") != sentinel_evidence.get("original_sha256"):
                raise CuratorStateCorruptError(
                    "quarantine evidence changed during recovery",
                    error_class="recover_evidence_changed",
                )
            self._write_unlocked(state)
            self._sentinel_path().unlink(missing_ok=False)
            return state

    # LLM: 隔离写失败不能无限刷 run_log: marker 存在即进入冷却窗口(与 error_class 无关),
    # 复用上一次失败审计(append 幂等, 不新增行), 冷却期满才再试一条新审计。
    # error_class 不参与匹配: 隔离失败(如 quarantine 目录被占)后哨兵可能半写残留,
    # 后续 tick 的损坏检测点漂移(load 报 unreadable → 哨兵检查报 quarantined),
    # 同 error_class 匹配会把同一故障的镜像误判为新故障, 每 tick 重试 → 无限刷屏。
    # 函数用途: 判断当前是否仍在隔离失败退避窗口内(环境级冷却)。
    def quarantine_backoff_eligible(self, error_class: str, now: str = "") -> bool:
        marker = self._backoff_path()
        if not marker.exists():
            return True
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            last = datetime.fromisoformat(str(payload.get("last_attempt_at") or ""))
        except (OSError, UnicodeError, ValueError, TypeError):
            return True  # marker 损坏/缺失: 不因退避状态阻断隔离尝试本身
        if last.tzinfo is None:
            return True
        current = datetime.fromisoformat(
            normalize_iso_time(now, default=utc_now_iso(), allow_empty=False)
        )
        elapsed = current.astimezone(timezone.utc) - last.astimezone(timezone.utc)
        return elapsed.total_seconds() >= _QUARANTINE_BACKOFF_SECONDS

    # LLM: 退避复用只读上次失败事实, 不新建状态; 解析失败视为无退避证据。
    # 函数用途: 读取隔离失败退避 marker 内容(供复用上次失败审计)。
    def quarantine_backoff_evidence(self) -> dict[str, object]:
        marker = self._backoff_path()
        if not marker.exists():
            return {}
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    # LLM: 退避 marker 只记结构化失败事实; 隔离成功后必须清除, 否则冷却窗口
    # 会把后续真实损坏误判为退避(隔离成功即证明环境已恢复)。
    # 函数用途: 记录隔离失败的最后尝试时间/次数/分类/一次性审计 run_id。
    # 函数用途: 在原请求仍可核实的短事务内更新唯一策展状态，不持门等待供应商。
    def record_quarantine_backoff(
        self,
        error_class: str,
        *,
        now: str = "",
        attempt_count: int = 1,
        run_id: str = "",
    ) -> None:
        payload = {
            "schema": "memory-curator-quarantine-backoff.v1",
            "error_class": str(error_class or "unreadable"),
            "last_attempt_at": normalize_iso_time(
                now, default=utc_now_iso(), allow_empty=False
            ),
            "attempt_count": max(1, int(attempt_count)),
            "run_id": str(run_id or "").strip(),
        }
        write_json_file_atomic_unlocked(self._backoff_path(), payload, sort_keys=True)

    # 函数用途: 定位损坏隔离哨兵路径(与 state.json 同目录)。
    def _sentinel_path(self) -> Path:
        return self.path.with_name("state.corrupt")

    # 函数用途: 定位隔离失败退避 marker 路径(与 state.json 同目录)。
    def _backoff_path(self) -> Path:
        return self.path.with_name("state.quarantine-backoff")

    # LLM: 所有 state mutation 都用原子 replace，禁止裸 write_text 截断游标文件。
    # 函数用途: 在已持锁状态写回 state。
    # LLM: 调用方已持state锁，仅核原同线程持T窗口，不在锁内倒取T；失效/复制窗口原typed拒绝，不能改租约或游标。
    # 函数用途: 在原短事务内部原子写入同一state，外层没有真实窗口时拒绝落盘。
    def _write_unlocked(self, state: MemoryCuratorState) -> None:
        write_json_file_atomic_unlocked(self.path, state.to_dict(), sort_keys=True)


def _model_catalog_owner(home):
    from ..owner_activity_index import orphan_owner_ref
    from ..user_space.owner_resolver import owner_identity_from_owner_id

    ref = orphan_owner_ref(home)
    if not ref:
        return None
    root, name = ref
    identity = owner_identity_from_owner_id(name)
    return SimpleNamespace(config_dir=root / "config", owner_provider=identity.provider,
                           owner_kind=identity.owner_kind, owner_id=identity.owner_id)


def curator_model_sources(home):
    """curator_source_revision 里模型目录版本取自哪几个文件；它们在这个人的主文件夹以外。"""
    from ..settings.model_profiles import model_catalog_paths

    owner = _model_catalog_owner(home)
    return model_catalog_paths(owner) if owner is not None else ()


def curator_source_revision(home, state=None):
    """目录指纹来自可信 owner 身份和原模型目录版本，不读档案正文；无法取证则保留原重探。"""
    from ..settings.model_profiles import model_catalog_generation
    from .curator_dispatch import dispatch_stamp

    if home is None:
        return ""
    try:
        owner = _model_catalog_owner(home)
        return dispatch_stamp(Path(home), state, model_catalog_generation(owner) if owner is not None else "")
    except (OSError, ValueError, sqlite3.Error):
        # keep: 读不出来源版本时不延长退避，仍由原入口核实。
        return ""


def curator_retry_deadline(home, state, now, *, config=None):
    """旧版失败仍按原时间与连续失败次数；新回执只约束它实际看到的那一代。"""
    from .curator_due import parse_time, range_failure_backoff

    if state.active_lease:
        return None
    retry = getattr(state, "dispatch_retry", {})
    if retry:
        if (config is not None and retry["config"] != config.revision()
                or retry["revision"] != curator_source_revision(home, state)):
            return None
        if retry["attempt"]:
            return retry["until"] if now < retry["until"] <= now + 3600 else None
    failure = parse_time(state.last_failure_at)
    if not state.last_failure_code or failure is None or range_failure_backoff(state):
        return None
    delay = curator_failure_retry_seconds(
        state.last_failure_code, max(30, min(300, config.interval_seconds)) if config else 300,
        consecutive_failures=max(0, int(state.consecutive_failures or 0)),
    )
    due = failure.timestamp() + delay
    return due if now < due else None


def first_enable_state(state, window):
    if (state.first_enable_after or state.last_run_at or state.last_success_at
            or state.per_thread_cursors or state.last_processed_audit_event_id):
        return state
    return replace(state, first_enable_after=max(0.0, window))


# LLM: 只投影新租约状态；死亡、过期和请求代次沿原共享判据，不在这里读写文件。
# 函数用途: 从锁内最新状态生成下一租约状态，持有者仍活着时返回空。
def _leased_state(state: MemoryCuratorState, request: CuratorLeaseRequest):
    request = replace(request, reason=_reason(request.reason))
    current = (request.now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if _lease_live(state.active_lease, now=current) and not stale_lease_reclaimable(state.active_lease):
        return None
    if request.purpose not in {"extract", "candidate_scan"}:
        raise ValueError("invalid curator lease purpose")
    pending, generations = (list(state.pending_reasons), dict(state.pending_reason_generations)) if request.purpose == "candidate_scan" else _bump_pending_reason(state, request.reason)
    lease = _new_lease(request, state.active_lease, current)
    dates = state.pending_local_dates
    if request.finalize_hour is not None:
        from .curator_due import daily_finalize_date, localized_now

        day = daily_finalize_date(state, localized_now(current, request.finalize_timezone),
                                  request.finalize_hour, window_seconds=request.finalize_window)
        if not day:
            return None
        lease["finalize_date"] = day
        if not any(row["date"] == day and row["source_range"]["kind"] == "finalize" for row in dates):
            dates = [*dates, new_curator_date_work(day, {"kind": "finalize", "messages": {}, "audit": ""},
                                                  {"messages": {}, "audit": ""})]
    lease["reason_generation"] = generations.get(request.reason, 0)
    if request.purpose == "candidate_scan":
        lease["purpose"] = request.purpose
    if request.purpose == "extract":
        state = first_enable_state(state, request.first_enable_after)
    return replace(
        state,
        pending_local_dates=dates,
        last_run_at=current.isoformat() if request.purpose == "extract" else state.last_run_at,
        active_lease=lease,
        dispatch_retry={} if state.dispatch_retry.get("attempt") else state.dispatch_retry,
        config_revision=str(request.config_revision or "").strip(),
        pending_reasons=pending,
        pending_reason_generations=generations,
        pending_requested_at=(state.pending_requested_at if request.purpose == "candidate_scan" else state.pending_requested_at or current.isoformat()),
    )


def new_curator_date_work(day, source, cursor):
    return {"date": day, "source_range": source, "cursor": cursor,
            "failure_type": "", "retry_at": "", "failed_at": "", "failure_count": 0}


# LLM: 仅在过期或确定死亡已经获准后构造身份；出生身份仍是 B5 的记录而非授权证明。
# 函数用途: 生成携上次接管来源、当前进程身份和有效期限的新租约。
def _new_lease(request: CuratorLeaseRequest, previous: dict[str, object], current: datetime):
    recovery = _lease_handover_recovery(previous, reclaimed_stale=_lease_live(previous, now=current), now=current)
    return {
        "lease_id": "memory-curator-lease-" + uuid.uuid4().hex,
        "run_id": "memory-curator-run-" + uuid.uuid4().hex,
        "reason": request.reason,
        "acquired_at": current.isoformat(),
        "expires_at": (current + timedelta(seconds=max(30, request.lease_seconds))).isoformat(),
        "pid": os.getpid(),
        "host": _local_hostname(),
        "process_identity": build_process_identity(),
        "recovery": recovery,
    }


# LLM: trigger reason 是机器枚举，未知文字不能创建隐藏调度分支。
# 函数用途: 校验并规范化触发原因。
def _reason(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in CURATOR_TRIGGER_REASONS:
        raise ValueError(f"unsupported memory curator trigger reason: {normalized or '-'}")
    return normalized


# LLM: 隔离哨兵读取失败同样 fail-closed: 无法证明隔离状态时不得假装已隔离或从头运行。
# 函数用途: 读取损坏隔离哨兵 JSON 元数据。
def _read_sentinel_payload(sentinel: Path) -> dict[str, object]:
    report = read_json_object_report(sentinel, context="memory_curator.corrupt_marker")
    if report.load_error:
        raise CuratorStateCorruptError(
            "memory curator quarantine marker is unreadable",
            error_class="quarantine_marker_unreadable",
        )
    payload = report.payload
    if not isinstance(payload, dict):
        raise CuratorStateCorruptError(
            "memory curator quarantine marker is not an object",
            error_class="quarantine_marker_unreadable",
        )
    return payload


# LLM: 原文件 hash 用于隔离副本命名与人工恢复比对, 不读取/保存正文。
# 函数用途: 计算 state.json 的 sha256 摘要。
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


# LLM: 旧租约按 expires_at；带执行阶段且同机持有者未确定死亡的租约不能因心跳故障被抢。
# 函数用途: 校验期限并判断租约仍有效，保护整轮执行和晋升尾段。
def _lease_live(lease: dict[str, object], *, now: datetime) -> bool:
    if not lease:
        return False
    try:
        expires = datetime.fromisoformat(str(lease.get("expires_at") or ""))
    except ValueError as exc:
        raise CuratorStateCorruptError(
            "memory curator lease has invalid expires_at",
            error_class="lease_invalid_expires_at",
        ) from exc
    if expires.tzinfo is None:
        raise CuratorStateCorruptError(
            "memory curator lease expires_at lacks timezone",
            error_class="lease_naive_expires_at",
        )
    return expires.astimezone(timezone.utc) > now.astimezone(timezone.utc) or execution_lease_protected(lease)


# LLM: 只保护主动续租标记的执行，不改变旧租约合同；同机不确定生死保守等待，确定死亡仍走 E11d。
# 函数用途: 为领取与事务恢复提供同一整轮执行保护判据。
def execution_lease_protected(lease: dict[str, object]) -> bool:
    if lease.get("phase") not in {"executing", "promotion"}:
        return False
    if str(lease.get("host") or "") != _local_hostname():
        return False
    pid = lease.get("pid")
    if type(pid) is not int or pid <= 0 or stale_lease_reclaimable(lease):
        return False
    return process_identity_is_live(lease.get("process_identity")) is True


# LLM: commit 只认精确 lease_id，run_id/reason 相似不能授权旧运行推进游标。
# 函数用途: 校验一次 state commit 的租约归属。
def _require_lease(state: MemoryCuratorState, lease_id: str) -> None:
    expected = str(state.active_lease.get("lease_id") or "")
    if not expected or expected != str(lease_id or ""):
        raise CuratorLeaseLostError("memory curator commit does not own the active lease")


# LLM: 成功投影只消费本租约的原因代次；retain_lease 保留原身份到晋升结束，不重复累计提交。
# 函数用途: 校验租约、提交游标与计数；Curator 后续晋升尚未完成时保留执行权。
def build_success_state(
    current: MemoryCuratorState,
    commit: CuratorSuccessCommit,
) -> MemoryCuratorState:
    _require_lease(current, commit.lease_id)
    lease_run_id = str(current.active_lease.get("run_id") or "")
    if not commit.run_id or lease_run_id != str(commit.run_id):
        raise CuratorLeaseLostError("memory curator run_id does not own the active lease")
    handled_reason = _reason(commit.reason)
    lease_reason = str(current.active_lease.get("reason") or "")
    if lease_reason != handled_reason:
        raise CuratorLeaseLostError("memory curator reason does not own the active lease")
    try:
        lease_generation = int(current.active_lease.get("reason_generation") or 0)
    except (TypeError, ValueError) as exc:
        raise CuratorLeaseLostError("memory curator lease has invalid reason generation") from exc
    current_generation = current.pending_reason_generations.get(handled_reason, 0)
    if lease_generation <= 0 or current_generation < lease_generation:
        raise CuratorLeaseLostError("memory curator reason generation does not own the active lease")
    preserve_newer_same_reason = current_generation > lease_generation
    remaining_reasons = [
        reason
        for reason in current.pending_reasons
        if reason != handled_reason or preserve_newer_same_reason
    ]
    committed_at = normalize_iso_time(
        commit.committed_at,
        default=utc_now_iso(),
        allow_empty=False,
    )
    cursors = {
        str(key): str(value)
        for key, value in commit.per_thread_cursors.items()
        if key and value
    }
    cursor_values = list(cursors.values())
    return replace(
        current,
        last_processed_message_id=(
            cursor_values[-1] if cursor_values else current.last_processed_message_id
        ),
        last_processed_audit_event_id=(
            str(commit.last_processed_audit_event_id or "").strip()
            or current.last_processed_audit_event_id
        ),
        per_thread_cursors=cursors,
        last_success_at=committed_at,
        checked_threads=commit.checked_threads,
        last_failure_code="",
        dispatch_retry={},
        consecutive_failures=0,
        active_lease=({**current.active_lease, "phase": "promotion"} if commit.retain_lease else {}),
        processed_count=current.processed_count
        + max(0, int(commit.processed_messages))
        + max(0, int(commit.processed_audit_events)),
        candidate_count=current.candidate_count + max(0, int(commit.candidate_count)),
        daily_event_count=current.daily_event_count + max(0, int(commit.daily_event_count)),
        pending_reasons=remaining_reasons,
        pending_requested_at=(current.pending_requested_at if remaining_reasons else ""),
        last_daily_finalize_date=max(commit.last_daily_finalize_date, current.last_daily_finalize_date),
        pending_local_dates=(current.pending_local_dates if commit.pending_local_dates is None
                             else commit.pending_local_dates),
        last_committed_run_id=commit.run_id,
    )


# LLM: Expired-lease recovery records identifiers and timestamps only; provider errors and user
# content are never copied into state or run audit.
# 函数用途: 为新 lease 生成结构化的上次崩溃接管来源。
def _expired_lease_recovery(
    lease: dict[str, object],
    *,
    now: datetime,
) -> dict[str, object]:
    if not lease:
        return {}
    if _lease_live(lease, now=now):
        return {}
    return {
        "kind": "expired_lease",
        "previous_run_id": str(lease.get("run_id") or ""),
        "previous_lease_id": str(lease.get("lease_id") or ""),
        "previous_expires_at": str(lease.get("expires_at") or ""),
        "recovered_at": now.astimezone(timezone.utc).isoformat(),
    }


# LLM: 租约写入与接管判断共用同一个主机名函数；换实现要两侧同步改，否则接管条件会静默失效。
# 函数用途: 返回本机主机名，供租约 host 字段和陈旧租约判断使用。
def _local_hostname() -> str:
    return socket.gethostname()


# 带身份的租约已在身份路径核验退出；身份不明时保留原先仅认 PID 不存在的兜底。
# Windows 的 os.kill(pid, 0) 可能终止目标进程，直接放弃探测。
def _pid_definitely_dead(pid: int, *, legacy_lease: bool = True) -> bool:
    if os.name == "nt":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return legacy_lease and linux_process_exited(pid)


# LLM: 本地 PID 兜底只用于同主机、非本进程且确定死亡的情形；
#   信息不全（缺 host/pid 或类型不对）不接管，损坏租约在 _lease_live 已按原 corrupt 路径拒绝。
#   本函数是"持有者已确定死亡"的唯一判据：acquire 的提前接管与 curator_commit 的事务恢复
#   都调用它，两侧判据不允许分叉（mc4-1802）。
# 函数用途: 判断未过期租约的持有者是否已确定死亡、可以提前接管或安全恢复其遗留事务。
def stale_lease_reclaimable(lease: dict[str, object]) -> bool:
    if not lease:
        return False
    if str(lease.get("host") or "") != _local_hostname():
        return False
    pid = lease.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    identity = lease.get("process_identity")
    if identity is not None:
        identity_live = process_identity_is_live(identity)
        if identity_live is False:
            return True
        if identity_live is True:
            return False
    if pid == os.getpid():
        return False
    return _pid_definitely_dead(pid, legacy_lease=identity is None)


# LLM: 接管事实只存结构化标识和时间，与 expired_lease 恢复同格式对齐；不能悄悄覆盖原租约，
#   原 lease_id/pid/expires_at 与接管时间都留档供日后核查。
# 函数用途: 为提前接管生成 stale_lease_reclaimed 结构化事实。
def _stale_lease_recovery(lease: dict[str, object], *, now: datetime) -> dict[str, object]:
    pid = lease.get("pid")
    return {
        "kind": "stale_lease_reclaimed",
        "previous_run_id": str(lease.get("run_id") or ""),
        "previous_lease_id": str(lease.get("lease_id") or ""),
        "previous_pid": pid if type(pid) is int else None,
        "previous_expires_at": str(lease.get("expires_at") or ""),
        "reclaimed_at": now.astimezone(timezone.utc).isoformat(),
    }


# LLM: acquire 的 pending 队列更新单独成函数，是为了让 acquire 长度守在 near-soft 阈值下；
#   首次出现的 reason 生成新代次，v1 旧状态里缺代次的 reason 补 1。
# 函数用途: 把待处理原因加入队列并返回更新后的队列与代次表。
def _bump_pending_reason(
    state: MemoryCuratorState,
    normalized_reason: str,
) -> tuple[list[str], dict[str, int]]:
    pending = list(state.pending_reasons)
    generations = dict(state.pending_reason_generations)
    if normalized_reason not in pending:
        pending.append(normalized_reason)
        generations[normalized_reason] = generations.get(normalized_reason, 0) + 1
    elif generations.get(normalized_reason, 0) <= 0:
        # Existing v1 state may contain a pending reason without a generation.
        generations[normalized_reason] = 1
    return pending, generations


# LLM: 接管事实按“这次是否提前接管”分流：提前接管写 stale 事实，其余沿用过期恢复事实；
#   两种事实格式对齐，都不覆盖原租约信息。
# 函数用途: 按接管类型为本次 lease 生成对应的 recovery 事实。
def _lease_handover_recovery(
    lease: dict[str, object],
    *,
    reclaimed_stale: bool,
    now: datetime,
) -> dict[str, object]:
    if reclaimed_stale:
        return _stale_lease_recovery(lease, now=now)
    return _expired_lease_recovery(lease, now=now)


__all__ = [
    "CuratorLeaseRequest",
    "CuratorLeaseLostError",
    "CuratorSuccessCommit",
    "CuratorStateCorruptError",
    "MemoryCuratorStateStore",
    "build_success_state",
    "stale_lease_reclaimable",
]


# LLM: 只读原quarantine backoff计数；本helper不写state、不授隔离许可，坏旧计数保持原首次尝试口径。
# 函数用途: 原隔离失败时计算下次退避的尝试次数。
def _quarantine_attempt_count(backoff):
    if not backoff.exists():
        return 1
    try:
        prior = json.loads(backoff.read_text(encoding="utf-8"))
        return int(prior.get("attempt_count") or 0) + 1
    except (OSError, UnicodeError, ValueError, TypeError):
        return 1
