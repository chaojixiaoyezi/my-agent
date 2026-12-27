
from __future__ import annotations

# LLM: FTS只属可重建投影；持久影子任务分批推进，换表、完成键和事件同事务提交。
# 模块用途: 提供索引维护、C完整重建和有界事件/封存段维护，不决定owner权限。

"""implements LocalStore maintenance, statistics, reset, FTS rebuild, and integrity checks.

这个文件只管维护类动作。
比如重建 FTS、清空索引准备重建、统计每种来源有多少记录，以及检查正文文件有没有丢。
"""

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Protocol

from ..common.host_path_safety import is_real_directory_within_or_raise, lstat_mode_or_none
from ..common.json_io import _sync_parent_directory, locked_json_path
from ..common.nofollow_fs import ensure_private_dir, unlink_file_beneath
from ..io.sqlite_connection import sqlite_error_details
from ..runtime_db.maintenance import execute_runtime_statement
from .body_chunks import (
    BodyReadError,
    SelectedBodyRow,
    empty_body_tables_in,
    offline_body_tables_allowed,
    read_stored_body,
    stored_byte_length,
)
from .event_segment_proofs import (
    EVENT_SEGMENT_VERIFY_KEY,
    EventSegmentCorrupt,
    LocalEventsDeletionVetoed,
    events_daily_has_segments,
    expire_quarantined_segments,
    quarantine_segment,
    quarantined_segments_due,
    read_segment_manifest,
    scan_segment_max_created_at,
    segment_day,
    segment_file_identity,
    segment_name_expired,
    segment_tail_precheck,
    verify_segment_absent,
)
from .events import (
    event_maintenance_deadline,
    event_maintenance_expired,
    event_maintenance_slice,
    event_segment_manifest_path,
    event_segments_dir,
    iter_event_jsonl_paths,
    maintain_due_event_rotation,
    read_events_db_identity,
)
from .search import FTS_ROWID_ALIGNED_KEY, fts_rowid_aligned

if TYPE_CHECKING:
    from ..user_space.storage_lanes import StorageLaneRequest


class DirectoryEntry(Protocol):
    def __call__(
        self, root: Path, parts: tuple[str, ...], cursor: dict, /, *, require_dir_fd: bool,
    ) -> tuple[str | None, dict, int, bool]: ...


# LLM: 缺库的事件目录只归固定 local.db 候选，不能给 legacy sqlite3 误建新库。
# 函数用途: 发现真实数据库、活动事件文件或显式纳入的只含封存段目录。
def local_store_candidate_exists(
    home: Path, path: Path, *, include_event_files: bool, include_segment_only_dirs: bool = False,
) -> bool:
    if not is_real_directory_within_or_raise(home, path.parent):
        return False
    files_mode = lstat_mode_or_none(path.parent / "files")
    if files_mode is not None and stat.S_ISLNK(files_mode):
        return False
    db_mode = lstat_mode_or_none(path)
    if db_mode is not None and stat.S_ISLNK(db_mode):
        return False
    db_is_file = db_mode is not None and stat.S_ISREG(db_mode)
    if not include_event_files:
        return db_is_file
    if not db_is_file and db_mode is not None:
        return False
    event_path = path.parent / "events.jsonl"
    event_mode = lstat_mode_or_none(event_path)
    if event_mode is not None and stat.S_ISLNK(event_mode):
        return False
    event_is_file = event_mode is not None and stat.S_ISREG(event_mode)
    if not event_is_file and event_mode is not None:
        return False
    if include_segment_only_dirs:
        segment_dir = event_segments_dir(event_path)
        seg_mode = lstat_mode_or_none(segment_dir)
        if seg_mode is not None and stat.S_ISLNK(seg_mode):
            return False
        if path.name == "local.db" and not (db_is_file or event_is_file):
            return events_daily_has_segments(segment_dir)
    return db_is_file or (path.name == "local.db" and event_is_file)


_EVENTS_PRUNE_PENDING_KEY = "events_prune_pending_ids"
STEADY_STATE_EVENTS_KEEP_LAST = 20000
STEADY_STATE_EVENTS_MAX_DELETE = 5000

# 积压追平时单拍最多执行的事件裁剪步数。
LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT = 16
# 单次增量回收最多释放的数据库页数。
LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT = 2048
# 空闲页占比达到该百分比才执行页回收。
LOCAL_STORE_VACUUM_FREE_PERCENT = 25
# 旧库一次性切换增量回收模式允许的最大库文件字节数。
LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES = 512 * 1024 * 1024
# 执行整库重建前要求的最小剩余磁盘字节数。
LOCAL_STORE_VACUUM_MIN_FREE_DISK_BYTES = 1024 * 1024 * 1024


# 函数用途: 库里留下的日记核对进度和改动计数。三个计数触发器缺一个就作不了证，答没有。
def installed_daily_index(conn):
    state = dict(conn.execute(
        "SELECT key,value FROM metadata WHERE key IN ('daily_index_epoch','daily_index_progress')"
    ))
    epoch = state.get("daily_index_epoch")
    if (isinstance(epoch, str) and epoch.isdecimal() and len(epoch) <= 19
            and conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name IN "
                             "('daily_index_add','daily_index_change','daily_index_remove')").fetchone()[0] == 3):
        return state.get("daily_index_progress"), int(epoch)
    return None


# LLM: 维护器通过 schema 提供的连接访问当前库，不缓存其它用户数据；显式 reset 保持旧契约。
# LLM: C仅rebuild与prune_events固定叶闭合，其它维护writer仍各守原真实链；事件只删本批实际DB删除的ID。
# 类用途: 管理全文索引与有界事件维护，保同库事务、恢复账本和JSONL独有记录。
class LocalStoreMaintenanceMixin:

    # LLM: 回收独立于事件裁剪；C沿原事务/末门，NONE整库转换只准小库、足够磁盘且非C。
    # 函数用途: 有界释放增量库空闲页，或明确解释旧库为何需要离线维护。
    def incremental_vacuum_step(self, *, max_pages: int = LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT,
                                allow_convert: bool = False, commit_gate=None) -> dict:
        if type(max_pages) is not int or max_pages <= 0:
            raise ValueError("incremental vacuum page budget must be positive")
        connection = self._connection
        write = commit_gate or (lambda operation: operation())
        try:
            with connection() as conn:
                before = _local_store_vacuum_state(conn)
            mode, free, pages, page_size = before
            before_size = os.stat(self.db_path).st_size
            due = _local_store_vacuum_due(before, max_pages)
            checkpoint_pending = _local_store_checkpoint_pending(self.db_path, before)
            mode_name = {0: "none", 1: "full", 2: "incremental"}.get(mode, "unknown")
            result = {"mode": mode_name, "performed": False}
            if mode not in (0, 2):
                return result
            if not due and not checkpoint_pending:
                return {**result, "deferred_reason": "below_threshold"}
            if mode == 0:
                reason = _local_store_conversion_deferral(
                    self.db_path, before, allow_convert=allow_convert)
                if reason is not None:
                    return {**result, "deferred_reason": reason}
                def convert():
                    with connection() as conn:
                        conn.execute("PRAGMA auto_vacuum=INCREMENTAL").fetchall()
                        conn.execute("VACUUM").fetchall()
                        conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?, 'false')",
                                     (FTS_ROWID_ALIGNED_KEY,))
                        conn.commit()

                write(convert)
                # VACUUM可能重排rowid并清掉对齐证明：提示本进程FTS升级，不等空闲冷发现退避。
                try:
                    from .fts_upgrade import note_active_store
                    note_active_store(self.db_path)
                except Exception:  # noqa: BLE001 可丢提示不影响已提交的转换。
                    pass
                mode_name = "converted"
            elif due:
                statement = f"PRAGMA incremental_vacuum({int(max_pages)})"
                def release_pages():
                    with connection() as conn:
                        execute_runtime_statement(conn, statement).fetchall()
                        conn.commit()

                write(release_pages)

            # LLM: checkpoint不在BEGIN内；C仍消费原末门，完整回填和物理缩小后才报释放量。
            # 函数用途: 返回SQLite自身的checkpoint状态，不把PASSIVE未回填完冒充成功。
            def checkpoint():
                with connection() as conn:
                    rows = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                    busy, frames, copied = rows[0]
                    state = _local_store_vacuum_state(conn)
                    if not busy and frames == copied and _local_store_checkpoint_pending(self.db_path, state):
                        # 常驻连接仍可保留已回填WAL，零等待重置才能落实旧片已完成的逻辑截短。
                        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                        conn.execute("PRAGMA busy_timeout=0").fetchall()
                        try:
                            rows = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                        finally:
                            conn.execute(f"PRAGMA busy_timeout={timeout}").fetchall()
                    return rows

            checkpoint_rows = write(checkpoint)
            with connection() as conn:
                _mode, after_free, after_pages, _page_size = _local_store_vacuum_state(conn)
            busy, frames, copied = checkpoint_rows[0]
            if busy or frames != copied or _local_store_checkpoint_pending(
                    self.db_path, (_mode, after_free, after_pages, page_size)):
                return {"mode": mode_name, "performed": False, "deferred_reason": "busy", "released_pages": 0,
                        "free_pages": after_free, "page_count": after_pages}
            physical_pages = max(0, before_size - os.stat(self.db_path).st_size) // page_size
            released_pages = (physical_pages if checkpoint_pending else
                              max(0, min(free - after_free, physical_pages)))
            return {"mode": mode_name, "performed": True,
                    "released_pages": released_pages,
                    "free_pages": after_free, "page_count": after_pages}
        except sqlite3.OperationalError as exc:
            if sqlite_error_details(exc).get("category") in {"busy", "locked"}:
                return {"performed": False, "deferred_reason": "busy"}
            raise

    # LLM: T8-30：参数逐个列出（架构守卫禁止 **kwargs 服务接口）；两个时长默认值取影子重建模块的常数，
    #   None 表示用它们（模块互相引用，定义时不能直接拿那边的常数做默认值）。
    # 函数用途: 由显式维护入口重建当前库，传递本实例的原正文和事件路径。
    def shadow_rebuild_to_incremental(
        self, *, fence_window_seconds: float | None = None, backup_retention_days: float | None = None,
        prune_first: bool = False, age_before: float | None = None, legal_hold: bool = False,
        now: float | None = None, disk_free_fn=None, phase_hook=None,
    ) -> dict:
        from .shadow_rebuild import (
            SHADOW_REBUILD_BACKUP_RETENTION_DAYS,
            SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS,
            shadow_rebuild_local_store,
        )

        return shadow_rebuild_local_store(
            self.db_path,
            fence_window_seconds=(SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS if fence_window_seconds is None
                                  else fence_window_seconds),
            backup_retention_days=(SHADOW_REBUILD_BACKUP_RETENTION_DAYS if backup_retention_days is None
                                   else backup_retention_days),
            prune_first=prune_first, age_before=age_before, legal_hold=legal_hold, now=now,
            disk_free_fn=disk_free_fn, phase_hook=phase_hook, _store=self,
        )

    # LLM: SQL每事务至多五千行；封存段按整段最大事件时间或按量证明过期，活动文件及其追加者互不干涉。
    # 函数用途: 后台推进一拍事件及段级维护，消化旧游标，不执行VACUUM。
    def prune_events_step(self, *, before: float, keep_last: int = 1000, max_delete: int = 256,
                          max_bytes: int = 256 * 1024, age_before: float | None = None,
                          commit_gate=None, idle: Callable[[], bool] | None = None):
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("event scan byte budget must be positive")
        # S2-1：age_before 是按龄上限（now − 保留天数）；None 时只按条数保留，与原行为一致。
        options = (float(before), max(0, int(keep_last)), min(STEADY_STATE_EVENTS_MAX_DELETE, max(1, int(max_delete))),
                   None if age_before is None else float(age_before))
        deadline = event_maintenance_deadline()
        prefix = {} if deadline is not None else None
        selected = deleted = 0
        progress = dict.fromkeys((
            "removed_segments", "removed_bytes", "scanned_bytes",
            "expired_by_age", "quarantined_segments", "failed_segments",
        ), 0)
        progress.update(complete=False, cursor={}, errors=[])
        reason = None
        free = pages = None
        try:
            # 首批仍给旧游标和封存段一次机会。每个后续批次从已提交的前缀接续，
            # 重新拿片锁、开启短事务并过写门。短请求即使已经结束，也让出本片剩余时间。
            lock_path = self.events_path.with_name(self.events_path.name + ".prune")
            while selected < options[2]:
                if event_maintenance_expired():
                    raise _EventStepBudgetExhausted
                limit = options[2] if deadline is None else min(options[2] - selected, _EVENT_PRUNE_SQL_ROWS_PER_SLICE)
                batch = (*options[:2], limit, options[3], prefix)
                with locked_json_path(lock_path, blocking=deadline is None):
                    first = selected == 0
                    if not first and idle is not None and not idle():
                        reason = "foreground"
                        break
                    chosen, removed, targets = _event_step_transaction(
                        self, lambda conn: _event_step_prepare(conn, batch),
                        commit_gate=commit_gate, deadline=deadline,
                    )
                    selected += chosen
                    deleted += len(removed)
                    if event_maintenance_expired():
                        raise _EventStepBudgetExhausted
                    if first:
                        progress = _event_jsonl_step(self, targets, max_bytes, age_before=options[3],
                                                     commit_gate=commit_gate)
                    # 只对加跑让步，首批已清完时不能因别户有请求而反复挂起。
                    if (chosen == limit or not progress["complete"]) and idle is not None and not idle():
                        reason = "foreground"
                        break
                if len(removed) != chosen:
                    progress["complete"] = False
                    break
                if chosen < limit or progress["errors"] or deadline is None:
                    break
            if reason is None and not event_maintenance_expired():
                with self._connection() as conn:
                    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
                    pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
        except LocalEventsDeletionVetoed as veto:
            # 否决的是当前批次，之前的提交不能报成零。
            veto.progress = {**(veto.progress or {}), "selected": selected, "deleted_db": deleted,
                             "deleted_jsonl": progress["removed_segments"], "scanned_bytes": progress["scanned_bytes"]}
            raise
        except _EventStepBudgetExhausted:
            reason = "budget_exhausted"
        except BlockingIOError:
            if deadline is None:
                raise
            reason = "event_prune_lock_busy"
        except sqlite3.Error as exc:
            details = sqlite_error_details(exc)
            if deadline is None or details.get("category") == "structural":
                raise
            if details.get("sqlite_primary_code") == sqlite3.SQLITE_INTERRUPT and event_maintenance_expired():
                reason = "budget_exhausted"
            elif details.get("category") in {"busy", "locked"}:
                reason = "event_prune_sqlite_busy"
            else:
                raise
        if reason is not None or (deadline is not None and selected >= options[2]):
            progress["complete"] = False
        return {**_event_prune_result(selected, deleted, progress["removed_segments"]),
                "partial": not progress["complete"], "cursor": progress["cursor"],
                "scanned_bytes": progress["scanned_bytes"], "expired_rows": {"deleted": deleted},
                "removed_segments": progress["removed_segments"], "removed_bytes": progress["removed_bytes"],
                "expired_by_age": progress["expired_by_age"], "quarantined_segments": progress["quarantined_segments"],
                "failed_segments": progress["failed_segments"],
                "errors": progress["errors"],
                **({"deferred_reason": reason} if reason is not None else {}),
                "free_page_reuse": {"available_pages": free, "page_count": pages},
                "physical_shrink": {"performed": False, "reason_code": "explicit_maintenance_required"}}

    # LLM: 只选seq连续前缀，SQL提交后独立过期封存段；预演不触碰文件或旧恢复账。
    # 函数用途: 裁剪一批旧事件并消化旧pending，不再逐行重写JSONL。
    def prune_events(self, *, before: float, keep_last: int = 1000, max_delete: int = 5000,
                     dry_run: bool = False) -> dict[str, int | bool]:
        options = (float(before), max(0, int(keep_last)), min(STEADY_STATE_EVENTS_MAX_DELETE, max(1, int(max_delete))))
        if dry_run:
            with self._connection() as conn:
                _read_pending_event_ids(conn)
                selected = _select_prunable_event_ids(conn, *options)
            return _event_prune_result(len(selected), 0, 0, dry_run=bool(dry_run))
        step_lock = (locked_json_path(self.events_path.with_name(self.events_path.name + ".prune")))
        with step_lock:
            selected_count, deleted, targets = _event_step_transaction(
                self, lambda conn: _prepare_event_prune(conn, options))
            # SQL 已提交；封存段 unlink 不持 SQLite 写锁，也不改活动文件。
            removed = self._prune_event_jsonl(set(targets))
        return _event_prune_result(selected_count, len(deleted), removed)

    # LLM: 只由显式/后台维护周期调用，每次至多max_delete；不在单事件热路径扫描，不VACUUM或清理records正文。
    # 函数用途: 按默认保留两万条、每批最多五千条执行一次可恢复维护。
    def prune_events_steady_state(self, *, keep_last: int = STEADY_STATE_EVENTS_KEEP_LAST,
                                 max_delete: int = STEADY_STATE_EVENTS_MAX_DELETE,
                                 before: float | None = None, dry_run: bool = False) -> dict[str, int | bool]:
        return self.prune_events(before=time.time() if before is None else before,
                                 keep_last=keep_last, max_delete=max_delete, dry_run=dry_run)

    # LLM: SQL已提交；段尾只读在门外，封存段unlink沿C原_local_write，活动文件永不改写。
    # 函数用途: 保留原整数接口，返回本拍整段删除数。
    def _prune_event_jsonl(self, target_ids: set[str]) -> int:
        from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES
        return _event_jsonl_step(self, target_ids, STORAGE_LANE_SLICE_BYTES)["removed_segments"]

    # LLM: 原钩子只在真正准备时消耗；大单文档仅一次有上限单行重试，不跳过正文或CAS。
    # 函数用途: 保留原无参整数接口并恢复或开始一次完整重建。
    def rebuild_fts(self) -> int:
        if not self.fts_available:
            return 0
        if _FTS_BATCH_LIMITS.get() is not None:
            # 有界调用中的 schema 初始化不得暗中同步跑完整个重建；原 pending 留给分步口。
            raise _FtsRebuildDeferred('fts rebuild deferred to bounded step')
        start_new = True
        original_prepare = self._prepare_fts_rebuild
        prepare_called = False

        # LLM: 栈内标记仅在实际调用旧钩子时改变，retiring前置返回不消耗它。
        # 函数用途: 第一次走旧准备钩子，后续每批仍真实准备。
        def prepare():
            nonlocal prepare_called
            if not prepare_called:
                prepare_called = True
                return original_prepare()
            return _fts_prepare(self)

        # 人工重建仍逐批提交，但准备耗时不能耗尽后台时间片而中断整次操作。
        limits = (256, 8 * 1024 * 1024, math.inf)
        while True:
            try:
                result = self._advance_fts_rebuild(limits, None, start_new, prepare)
            except _FtsByteBudget as exc:
                if not limits[1] < exc.required_bytes <= _FTS_SYNC_SINGLE_MAX_BYTES:
                    raise
                single = (1, exc.required_bytes, math.inf)
                result = self._advance_fts_rebuild(single, None, start_new, prepare)
            if result['status'] == 'complete':
                return int(result['copied'])
            if result['status'] != 'retiring':
                start_new = False
            if not result.get('progressed', False):
                raise _FtsRebuildDeferred('fts rebuild deferred: batch budget exhausted')

    # LLM: 正文准备和维护者锁等待在门外；C的新写仅沿原事务端口，旧active始终保留到发表。
    # 函数用途: 推进一个有行数、字节及协作时间预算的可恢复批次。
    def rebuild_fts_step(self, *, max_rows=256, max_bytes=8 * 1024 * 1024,
                         max_ms=250, max_records=None, cancellation=None, start_new=False):
        if not self.fts_available:
            return {'status': 'complete', 'copied': 0, 'job_id': None, 'progressed': False}
        limits = _fts_limits(max_rows, max_bytes, max_ms, max_records)
        return self._advance_fts_rebuild(limits, cancellation, start_new, self._prepare_fts_rebuild)

    # LLM: 同步与显式step共用唯一状态机；准备依赖每批执行，验证及提交从不绕过原真实叶。
    # 函数用途: 在维护旁锁内推进一拍，兼容旧同步一次准备入口与新分批入口。
    def _advance_fts_rebuild(self, limits, cancellation, start_new, prepare):
        _fts_check_cancel(cancellation)
        with _fts_rebuild_lock(self):
            with self._connection() as conn:
                job = _fts_job(conn)
                legacy_delta = job is not None and job["phase"] != "complete" and _fts_has_legacy_capture(conn)
            if job is None or (job['phase'] == 'complete' and start_new):
                _fts_check_space(self)
                if job is not None:
                    cleanup = _fts_cleanup_locked(self, limits)
                    if cleanup['pending']:
                        return _fts_reply(job, 'retiring', cleanup['removed'] > 0)
                _fts_start(self, job)
            elif job['phase'] == 'complete':
                self._fts_needs_rebuild = False
                return _fts_reply(job, 'complete', False)
            elif legacy_delta:
                _fts_migrate_delta(self, job)
            _fts_check_cancel(cancellation)
            token = _FTS_BATCH_LIMITS.set(limits)
            try:
                snapshot = prepare()
            finally:
                _FTS_BATCH_LIMITS.reset(token)
            _fts_check_cancel(cancellation)
            if (not snapshot.finished and not snapshot.selected
                    and snapshot.mode in {'copy', 'delta', 'delta_live', 'verify', 'map_gc', 'map'}):
                return _fts_reply(snapshot.job, 'partial', False)

            # LLM: 原验证叶在任何影子写前执行；回调及完整正文仅存当前栈。
            # 函数用途: 验证并提交本批或最终换名。
            def operation(conn):
                self._validate_fts_rebuild(conn, snapshot)
                return _fts_apply(self, conn, snapshot)

            result = _fts_transaction(self, operation)
            self._fts_needs_rebuild = result['status'] != 'complete'
            return result

    # LLM: 退休副本不在发表事务内DROP，清理仍复用原写门及删除防护。
    # 函数用途: 显式分批回收旧索引和manifest。
    def cleanup_fts_retired_step(self, *, max_rows=256, max_bytes=8 * 1024 * 1024,
                                 max_ms=250, cancellation=None):
        limits = _fts_limits(max_rows, max_bytes, max_ms, None)
        _fts_check_cancel(cancellation)
        with _fts_rebuild_lock(self):
            return _fts_cleanup_locked(self, limits)


    # LLM: 原无参同步入口一次调用合同保留；显式step每次调用，ContextVar只含纯预算。
    # 函数用途: 在写门外准备本批完整raw行及正文。
    def prepare_fts_downgrade_step(
        self, *, target: str, target_schema_fingerprint: str | None = None,
        expected_job_id: str | None = None, max_rows: int = 256,
    ) -> dict:
        """离线回退一片。停服并关闭所有写端后，方可根据 ready 回执切用旧版。"""
        if target == "1117":
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_FLAT_LAYOUT_UNVERIFIED",
                "1117 使用平铺正文。先逐条验证离线副本的正文路径、摘要和引用，再由旧版读取验收。")
        if target != "1203" or not isinstance(target_schema_fingerprint, str) or (
                re.fullmatch(r"[0-9a-f]{64}", target_schema_fingerprint) is None):
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_TARGET_INVALID",
                "指定 1203，并提供该版本实际解释器和源码计算的 SQLite 结构摘要。")
        if expected_job_id is not None and (not isinstance(expected_job_id, str)
                or re.fullmatch(r"[0-9a-f]{32}", expected_job_id) is None):
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_JOB_INVALID",
                "从上一片回执复制 job_id 后重试。")
        if type(max_rows) is not int or not 1 <= max_rows <= 256:
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_ROWS_INVALID",
                "每片 max_rows 须为 1 到 256 的整数。")

        try:
            with _fts_downgrade_gate(self):
                return _fts_transaction(self, lambda conn: _fts_downgrade_step(
                    self, conn, target_schema_fingerprint, expected_job_id, max_rows))
        except _FtsRebuildDeferred as exc:
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_FENCE_UNAVAILABLE",
                "停止所有写端。按错误摘要核对重建锁、原任务代次和结构，再用同一 job_id 重试。",
                error_type=type(exc).__name__, detail=str(exc))
        except (sqlite3.Error, OSError, ValueError) as exc:
            details = sqlite_error_details(exc) if isinstance(exc, sqlite3.Error) else {}
            return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_OFFLINE_REQUIRED",
                "确认 Gateway、监督进程及所有 SQLite 写端已停止。按错误摘要检查库代次后，再用同一 job_id 重试。",
                error_type=type(exc).__name__, detail=str(exc), sqlite_category=details.get("category"))

    def _prepare_fts_rebuild(self):
        return _fts_prepare(self)

    # LLM: 比较本批完整raw值及类型、任务代次、结构及文件版本；不在写门重读正文。
    # 函数用途: 保留原验证注入点，在影子写和发表前拒绝变化。
    def _validate_fts_rebuild(self, conn, snapshot):
        _fts_validate(self, conn, snapshot)

    def reset(self, *, remove_content_files: bool = False, reset_events_file: bool = True) -> None:
        with self._connection() as conn:
            if self.fts_available:
                conn.execute("DELETE FROM records_fts")
            for body_table in ("ls_body", "ls_body_revision"):
                if conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (body_table,),
                ).fetchone() is not None:
                    conn.execute(f"DELETE FROM {body_table}")
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM records")
            conn.commit()
        if reset_events_file:
            ensure_private_dir(self.events_path.parent)
            self.events_path.write_text("", encoding="utf-8")
        if remove_content_files:
            self._remove_content_files()

    def _remove_content_files(self) -> None:
        """Best-effort cleanup for content files after database reset."""
        try:
            if not stat.S_ISDIR(self.files_dir.lstat().st_mode):
                return
        except FileNotFoundError:
            return
        for directory in (self.files_dir, *_record_bucket_directories(self.files_dir)):
            try:
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    continue
            except FileNotFoundError:
                continue
            for path in directory.glob("*.txt"):
                try:
                    unlink_file_beneath(self.files_dir, path.relative_to(self.files_dir).parts)
                except OSError:
                    continue

    def count_records(self, *, source_type: str | None = None) -> int:
        """统计记录数，可按 source_type 过滤。"""

        where, params = self._record_filters(source_type=source_type)
        with self._connection() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM records {where}", params).fetchone()[0])

    def source_counts(self) -> dict[str, int]:
        """按 source_type 汇总记录数。"""

        with self._connection() as conn:
            rows = conn.execute(
                "SELECT source_type, COUNT(*) AS count FROM records GROUP BY source_type ORDER BY source_type"
            ).fetchall()
        return {str(row["source_type"]): int(row["count"]) for row in rows}

    # 函数用途: 读本库日记核对进度。由原记录事务标记变动，旧版改写和删除也会使完成证明失效。
    def daily_index_progress(self):
        with self._connection() as conn:
            current = installed_daily_index(conn)
            if current is not None:
                return current
            # 缺失任一触发器就重核本库，不把安装前的进度当成已覆盖。
            conn.execute("BEGIN IMMEDIATE")
            # 并发首次接管时，拿到写权后再核一次，不能抹掉别人已经提交的进度。
            current = installed_daily_index(conn)
            if current is not None:
                conn.rollback()
                return current
            for statement in (
                "CREATE TRIGGER IF NOT EXISTS daily_index_add AFTER INSERT ON records WHEN NEW.source_type='daily_event'",
                "CREATE TRIGGER IF NOT EXISTS daily_index_change AFTER UPDATE ON records "
                "WHEN NEW.source_type='daily_event' OR OLD.source_type='daily_event'",
                "CREATE TRIGGER IF NOT EXISTS daily_index_remove AFTER DELETE ON records WHEN OLD.source_type='daily_event'",
            ):
                conn.execute(statement + " BEGIN UPDATE metadata SET value=CAST(value AS INTEGER)+1 "
                             "WHERE key='daily_index_epoch'; END")
            conn.execute("DELETE FROM metadata WHERE key='daily_index_progress'")
            conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('daily_index_epoch','0')")
            conn.commit()
            return None, 0

    # 函数用途: 先提交投影变更，再有条件地提交两条续点，迟到的旧片不能覆盖新进度。
    def save_daily_index_progress(self, previous, value):
        with self._connection() as conn:
            if previous is None:
                conn.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('daily_index_progress',?)", (value,))
            else:
                conn.execute("UPDATE metadata SET value=? WHERE key='daily_index_progress' AND value=?", (value, previous))
            conn.commit()

    # LLM: 只读一页同来源类型的记录身份、标题、元数据和内容哈希，按 source_id 续页并走 (source_type, source_id) 索引；
    #   不读正文文件、不写库，供派生投影（如 Daily 经历）做有界对账，删除仍走 records.delete_record 原入口。
    #   单行元数据坏了只给空字典，不让一行坏账卡住整页对账。
    # 函数用途: 分页列出某一来源类型的记录摘要。
    def record_page(self, source_type: str, *, after_source_id: str = "", limit: int = 64,
                    source_ids: list[str] | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            if source_ids is None:
                rows = conn.execute(
                    "SELECT id, source_id, title, metadata_json, content_hash FROM records "
                    "WHERE source_type = ? AND source_id > ? ORDER BY source_id LIMIT ?",
                    (str(source_type), str(after_source_id or ""), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, source_id, title, metadata_json, content_hash FROM records "
                    "WHERE source_type=? AND source_id IN (SELECT value FROM json_each(?)) LIMIT ?",
                    (source_type, json.dumps(source_ids), max(1, int(limit))),
                ).fetchall()
        page = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            page.append({"id": row["id"], "source_id": row["source_id"], "title": row["title"],
                         "content_hash": row["content_hash"], "metadata": metadata if isinstance(metadata, dict) else {}})
        return page

    def missing_content_files(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """按索引分页检查；原全文摘要能证明预览完整时，文件缺失不影响读取。"""
        from .records import complete_preview, managed_body

        missing: list[dict[str, Any]] = []
        position = ()
        with self._connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            while True:
                where = "WHERE (updated_at, rowid) < (?, ?)" if position else ""
                rows = conn.execute(
                    f"""SELECT rowid, updated_at, created_at, id, source_type, source_id, title, content_path,
                               content_hash, content_preview
                        FROM records {where} ORDER BY updated_at DESC, rowid DESC LIMIT 128""",
                    position,
                ).fetchall()
                for row in rows:
                    reason = None
                    if "created_at" in row.keys() and "content_hash" in row.keys():
                        try:
                            if (offline_body_tables_allowed(self.db_path.parent)
                                    # absent: _body_table_locations 只在建库那一步设置（schema.py:290）；没走那一步的库就没有正文表位置提示
                                    and not empty_body_tables_in(conn, getattr(self, "_body_table_locations", None))):
                                if read_stored_body(conn, row, text=False) is not None:
                                    continue
                        except BodyReadError as exc:
                            reason = exc.reason
                    path = self._resolve_content_path(row["content_path"])
                    if reason is None and row["content_path"] and path.exists():
                        continue
                    if (reason is None and "content_preview" in row.keys() and "content_hash" in row.keys()
                            and managed_body(self, row) is not None and complete_preview(row) is not None):
                        continue
                    item = {"id": row["id"], "source_type": row["source_type"], "source_id": row["source_id"],
                            "title": row["title"], "content_path": str(path) if row["content_path"] else ""}
                    if reason is not None:
                        item["reason"] = reason
                    missing.append(item)
                    if limit > 0 and len(missing) >= limit:
                        return missing
                if len(rows) < 128:
                    return missing
                position = rows[-1]["updated_at"], rows[-1]["rowid"]

    def stats(self) -> dict[str, Any]:
        """返回本地事实源的当前状态。"""

        self.take_waiting_rows()
        with self._connection() as conn:
            record_count = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            event_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "files_dir": str(self.files_dir),
            "events_path": str(self.events_path),
            "fts5_enabled": self.fts_available,
            "record_count": record_count,
            "event_count": event_count,
        }


# LLM: 固定只读PRAGMA，不创建连接、不提交；调用者决定使用普通或C读取入口。
# 函数用途: 同一连接读取回收模式、空闲页、总页数和页字节数。
def _local_store_vacuum_state(conn):
    return tuple(int(conn.execute(f"PRAGMA {name}").fetchone()[0])
                 for name in ("auto_vacuum", "freelist_count", "page_count", "page_size"))


# LLM: FULL库由SQLite自己管理；NONE只按比例转换，INCREMENTAL也允许达到绝对页预算时推进。
# 函数用途: 用纯状态判断有没有达到页回收阈值。
def _local_store_vacuum_due(state, max_pages=LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT):
    mode, free, pages, _page_size = state
    ratio_due = free * 100 >= LOCAL_STORE_VACUUM_FREE_PERCENT * max(1, pages)
    return (mode == 0 and ratio_due) or (mode == 2 and (free >= max_pages or ratio_due))


# LLM: 只stat主库，不开关原db/sidecar文件FD；读者阻碍checkpoint时，逻辑已缩小但物理仍大须继续延期。
# 函数用途: 识别增量库尚未完成物理截短的回填责任。
def _local_store_checkpoint_pending(db_path, state):
    mode, _free, pages, page_size = state
    return mode == 2 and os.stat(db_path).st_size > pages * page_size


# LLM: WAL可能承载尚未回填的增长，转换资源限额必须取逻辑库和主文件中的较大值。
# 函数用途: 只读判定旧NONE库是否允许整库转换，C及资源不足不构造新的维护写者。
def _local_store_conversion_deferral(db_path, state, *, allow_convert):
    size = max(os.stat(db_path).st_size, state[2] * state[3])
    if not allow_convert or size > LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES:
        return "offline_vacuum_required"
    if shutil.disk_usage(db_path.parent).free < LOCAL_STORE_VACUUM_MIN_FREE_DISK_BYTES + 2 * size:
        return "insufficient_disk"
    return None


# LLM: metadata旧pending也属于恢复责任，不能只看已经删空的SQL范围而漏掉JSONL清账。
#   S2-1：按龄上限到期时只报"至少 1 条"（最老一行已过期），不为精确计数全扫无 created_at 索引的表。
# 函数用途: 在一个只读事务快照中取得事件积压、恢复标记和页回收状态。
def _local_events_snapshot(conn, db_path, age_before=None):
    if event_maintenance_expired():
        raise _EventStepBudgetExhausted
    bounded = event_maintenance_deadline() is not None
    if bounded:
        conn.set_progress_handler(event_maintenance_expired, 1000)
    try:
        # 两个独立极值子查询才命中SQLite MIN/MAX优化；合并聚合会全扫历史事件索引。
        lo, hi = conn.execute("SELECT (SELECT MIN(seq) FROM events), (SELECT MAX(seq) FROM events)").fetchone()
        backlog = max(0, hi - lo + 1 - STEADY_STATE_EVENTS_KEEP_LAST) if lo is not None and hi is not None else 0
        if backlog and _count_event_prefix(conn, STEADY_STATE_EVENTS_KEEP_LAST + 1) <= STEADY_STATE_EVENTS_KEEP_LAST:
            # seq有空洞时跨度会高估；至多检查固定保留窗口，不能让已经空闲的库永久假积压。
            backlog = 0
        if not backlog and age_before is not None and lo is not None and conn.execute(
                "SELECT 1 FROM events WHERE seq=? AND created_at < ?", (lo, age_before)).fetchone() is not None:
            backlog = 1
        resumable = conn.execute(
            "SELECT 1 FROM metadata WHERE key IN ('events_prune_cursor', 'events_prune_pending_ids') LIMIT 1"
        ).fetchone() is not None
        state = _local_store_vacuum_state(conn)
        return backlog, resumable, state, _local_store_checkpoint_pending(db_path, state), read_events_db_identity(conn)
    except sqlite3.Error as exc:
        if event_maintenance_expired() and sqlite_error_details(exc).get("sqlite_primary_code") == sqlite3.SQLITE_INTERRUPT:
            raise _EventStepBudgetExhausted from exc
        raise
    finally:
        if bounded:
            conn.set_progress_handler(None, 0)


# LLM: 仅SQLite API打开发现器给出的既有库，mode=ro不改业务/schema；允许SQLite管理自身WAL/SHM。
#   此辅助文件边界由恢复派发显式批准；不用immutable忽略活跃WAL，也不手工开关或删除db/sidecar FD。
# 函数用途: 构造Store前识别真正空闲的库，保证协调器空闲片零业务提交。
def _local_events_precheck(db_path, age_before=None):
    from ..io.sqlite_pool import open_budgeted_sqlite
    if event_maintenance_expired():
        raise _EventStepBudgetExhausted
    try:
        if os.stat(db_path).st_size == 0:
            return None
    except FileNotFoundError:
        return None
    conn = open_budgeted_sqlite(db_path, db_path.as_uri() + "?mode=ro", uri=True, timeout=0.0)
    try:
        conn.execute("BEGIN")
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('events','metadata')")}
        return _local_events_snapshot(conn, db_path, age_before) if tables == {"events", "metadata"} else None
    finally:
        conn.close()


def _local_events_alignment_needed(conn):
    """只读区分缺投影、未完整active和未对齐；不在读取中盖完成标记。"""
    from .schema import _FTS_ACTIVE_COMPLETE_KEY

    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='records_fts'").fetchone() is None:
        return (conn.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone() is not None
                and conn.execute('SELECT 1 FROM records LIMIT 1').fetchone() is not None)
    metadata = dict(conn.execute("SELECT key,value FROM metadata WHERE key IN (?, ?, ?)",
        (FTS_ROWID_ALIGNED_KEY, 'records_fts_rebuild_pending', _FTS_ACTIVE_COMPLETE_KEY)).fetchall())
    if _FTS_ACTIVE_COMPLETE_KEY in metadata and metadata[_FTS_ACTIVE_COMPLETE_KEY] != 'true':
        return True
    if (FTS_ROWID_ALIGNED_KEY not in metadata and metadata.get('records_fts_rebuild_pending') != 'true'
            and conn.execute('SELECT 1 FROM records_fts LIMIT 1').fetchone() is None):
        return False
    return not fts_rowid_aligned(conn)


def _local_events_extra_work(db_path, age_before=None):
    """预检只发现封存段与到期隔离段的责任，段尾读取留给执行步骤以免重复消耗预算。"""
    directory = event_segments_dir(db_path.parent / 'events.jsonl')
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if event_maintenance_expired():
                    raise _EventStepBudgetExhausted
                if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                    return True
    except FileNotFoundError:
        pass
    return quarantined_segments_due(directory, age_before)


# LLM: 只驱动原冻结裁剪step；最多16拍，每拍共用累计JSONL字节和协作时间限制。
# 函数用途: 追赶一个Store并在事件阶段后执行一次独立页回收。
def _local_events_advance(
    store, request, snapshot, budget, receipt, *, idle, segments_due=False, age_before=None, commit_gate=None,
):
    if snapshot is None:
        with store._connection() as conn:
            snapshot = _local_events_snapshot(conn, store.db_path, age_before)
    backlog, resumable = snapshot[:2]
    receipt["backlog"] = backlog
    deleted_db = deleted_jsonl = 0
    scanned_bytes = receipt['bytes']
    segments_pending = segments_due
    if backlog or resumable or segments_due:
        for step in range(LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT):
            if event_maintenance_expired() or budget.exhausted(size=scanned_bytes):
                break
            remaining = budget.max_bytes - scanned_bytes
            if remaining <= 0:
                break
            options = {
                "before": request.now,
                "idle": idle,
                "keep_last": STEADY_STATE_EVENTS_KEEP_LAST,
                "max_delete": STEADY_STATE_EVENTS_MAX_DELETE,
                "max_bytes": remaining,
                "age_before": age_before,
            }
            if commit_gate is not None:
                options["commit_gate"] = commit_gate
            # 首批只放行一次。内层返回后才抵达的前台请求也会结束本片的空闲窗口。
            if step and not idle():
                receipt["deferred_reason"] = "foreground"
                break
            result = store.prune_events_step(**options)
            deleted_db += result["deleted_db"]
            deleted_jsonl += result["deleted_jsonl"]
            scanned_bytes += result["scanned_bytes"]
            segments_pending = result['partial']
            backlog = max(0, backlog - result["deleted_db"])
            receipt.update(deleted_items=deleted_db, bytes=scanned_bytes, backlog=backlog)
            if reason := result.get('deferred_reason'):
                receipt['deferred_reason'] = reason
            if result.get('errors'):
                from ..contracts.storage_lane_budget import STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT
                receipt['errors'] = (receipt['errors'] + result['errors'])[:STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT]
                break
            if reason or not segments_pending:
                break
    if receipt.get("deferred_reason") or event_maintenance_expired() or budget.exhausted(size=scanned_bytes):
        vacuum = {"performed": False, "deferred_reason": receipt.get("deferred_reason", "budget_exhausted")}
        # SQL 提交就是续点。到期后不再重读，仅保留待复核的前像和本批已确认计数。
        after = (backlog, *snapshot[1:])
    else:
        vacuum = store.incremental_vacuum_step(allow_convert=request.commit is None, commit_gate=commit_gate)
        receipt["freed_bytes"] = vacuum.get("released_pages", 0) * snapshot[2][3]
        if event_maintenance_expired():
            raise _EventStepBudgetExhausted
        with store._connection() as conn:
            after = _local_events_snapshot(conn, store.db_path, age_before)
    return deleted_db, deleted_jsonl, scanned_bytes, vacuum, after, segments_pending


def _local_events_database_page(request, cursor, budget, receipt, *, workspace_exists, directory_entry):
    from ..contracts.storage_lane_budget import STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT

    home = Path(request.home.owner_home_dir)
    fixed = ("data/local_store.sqlite3", "data/local_store/local.db", "local_store/local.db")
    parts = ("workspace", "runtime", "workspaces")
    index = cursor.get("fixed_index", 0)
    if type(index) is not int or not 0 <= index <= len(fixed):
        index = 0
    while not budget.exhausted(receipt["items"], receipt["bytes"]):
        if index < len(fixed):
            path = home / fixed[index]
            index += 1
            cursor["fixed_index"] = index
            fixed_candidate = True
        else:
            fixed_candidate = False
            if not workspace_exists(home, parts):
                return None, True
            try:
                scope, position, visited, complete = directory_entry(
                    home, parts, cursor.get("directory", {}), require_dir_fd=os.name != "nt",
                )
            except (OSError, ValueError) as exc:
                receipt["errors"].append({"code": type(exc).__name__, "path": "/".join(parts)})
                return None, False
            receipt["items"] += visited
            cursor["directory"] = position
            if complete:
                return None, True
            if scope is None:
                continue
            path = home.joinpath(*parts, scope, "local_store", "local.db")
        try:
            exists = local_store_candidate_exists(home, path, include_event_files=True)
        except OSError as exc:
            cursor["cycle_pending"] = True
            if len(receipt["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
                receipt["errors"].append({"code": "local_store_discovery", "path": path.relative_to(home).as_posix(),
                                          "errno": exc.errno})
            continue
        if exists:
            if fixed_candidate:
                receipt["items"] += 1
            return path, False
    return None, False


# LLM: S2-1：沿 runtime_history 同一严格加载器只读本 owner 策略；读不出返回 (None, error)，调用方只关闭按龄删除。
# 函数用途: 取本 owner 的保留策略，供 legal hold 否决与按龄上限使用。
def _local_events_retention(request):
    from ..memory_store.retention_scan import _load_policy

    return _load_policy(Path(request.home.owner_retention_json))


# LLM: 双轨审查 D-P1-1：本库事件行与封存段都不带任务身份，无法按任务排除；策略里有任何 legal hold（整 owner 或按任务）
#   就整条不删。策略文件在但读不出或无效时 legal hold 不可知，同样不删；文件不存在时没有任何 hold，按条数保留照旧（S2-1 D-7）。
#   存储通道与日维护/transition/配额续作两条执行入口都按执行时现读的策略调用它，不信闸门读到的旧结论。
# 函数用途: 给出本 owner 策略对本库事件删除的否决原因；None 表示可删。
def local_events_deletion_veto(policy, policy_error) -> str | None:
    from ..memory_store.retention_models import MEMORY_RETENTION_POLICY_MISSING

    if policy_error is not None and policy_error.error_code != MEMORY_RETENTION_POLICY_MISSING:
        return "retention_not_safe"
    if policy is not None and policy.legal_hold:
        return "legal_hold"
    if policy is not None and policy.legal_hold_task_ids:
        return "legal_hold_task"
    return None


# 按龄删除时若策略已关闭或收紧保留天数，同样以 retention_refused 停止。
# 函数用途: 在破坏性提交前复核本 owner 当前保留策略，被否决时抛出 LocalEventsDeletionVetoed。
def _check_local_events_policy_before_commit(
    policy_path: Path, *, now: float, age_before: float | None,
) -> None:
    from ..memory_store.retention_scan import _load_policy

    policy, policy_error = _load_policy(policy_path)
    veto = local_events_deletion_veto(policy, policy_error)
    if veto is not None:
        raise LocalEventsDeletionVetoed(veto)
    if age_before is not None:
        current_age_before = (
            now - policy.audit_days * 86400.0
            if policy is not None and policy_error is None and policy.maintenance_enabled
            and policy.audit_days > 0
            else None
        )
        if current_age_before is None or current_age_before < age_before:
            raise LocalEventsDeletionVetoed("retention_refused")


# 函数用途: 构造本地事件普通维护路径的提交前策略写门。
def build_local_events_policy_gate(policy_path: Path, *, now: float, age_before: float | None):
    # 函数用途: 在提交前复读策略 JSON，允许时执行操作，否决时抛 LocalEventsDeletionVetoed。
    def gate(operation):
        _check_local_events_policy_before_commit(policy_path, now=now, age_before=age_before)
        return operation()

    return gate


class _LocalEventsAdmissionError(Exception):
    """区分调用方撤权和可按通道回执处理的磁盘故障。"""


def _local_events_write_gate(request, policy_gate):
    if request.commit is None:
        return policy_gate

    def gate(operation):
        io_error = None

        def apply():
            nonlocal io_error
            try:
                return policy_gate(operation)
            except (OSError, sqlite3.Error) as exc:
                io_error = exc
                raise

        try:
            return request.run_write(apply)
        except (OSError, sqlite3.Error) as exc:
            if exc is io_error:
                raise
            raise _LocalEventsAdmissionError() from exc

    return gate


# LLM: owner发现器是唯一路径来源；空闲预检不构造Store，实际维护只沿LocalStore原_local_write写门。
#   游标额外保存一个布尔cycle_pending，跨DB证明本轮全部空闲；不另建维护状态或配额账。
# 函数用途: 在同一预算内越过空闲库；遇到维护工作时先交付当前库的回执。
def maintain_local_events_lane(
    request: StorageLaneRequest, *, idle: Callable[[], bool],
    workspace_exists: Callable[[Path, tuple[str, ...]], bool], directory_entry: DirectoryEntry,
) -> dict:
    from ..contracts.storage_lane_budget import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
        lane_cycle_generation,
    )

    generation = lane_cycle_generation(request.cursor)
    cursor = {"cycle_generation": generation}
    cursor.update({key: val for key, val in request.cursor.items() if key in {
        "fixed_index", "directory", "cycle_pending", "after", "phase",
    } and "fixed_index" in request.cursor})
    receipt = {"cursor": cursor, "complete": False, "items": 0, "bytes": 0, "deleted_items": 0,
               "freed_bytes": 0, "backlog": 0, "skipped": {"vacuum_deferred": 0}, "errors": [],
               "cycle_generation": generation}
    policy, policy_error = _local_events_retention(request)
    veto = "legal_hold" if request.legal_hold else local_events_deletion_veto(policy, policy_error)
    if veto is not None:
        # hold 期间本轮无事可做；策略读不出时不算完成，修好后本轮还要再来。
        return {**receipt, "complete": veto != "retention_not_safe", "deferred_reason": veto}
    # S2-1（D-7）：按龄上限复用 audit_days；策略读不出或维护关闭时不按龄删除（按条数保留与逐段按量证明照旧）。
    age_before = (request.now - policy.audit_days * 86400.0
                  if policy is not None and policy_error is None and policy.maintenance_enabled
                  and policy.audit_days > 0 else None)
    budget = request.budget.capped(
        items=getattr(request.config, "retention_scan_slice_entries", STORAGE_LANE_SLICE_ENTRIES),
        size=getattr(request.config, "retention_scan_slice_bytes", STORAGE_LANE_SLICE_BYTES),
        ms=getattr(request.config, "retention_scan_slice_ms", STORAGE_LANE_SLICE_MS),
    )
    inherited = event_maintenance_deadline()
    if inherited is not None and inherited < budget.deadline:
        budget = replace(budget, deadline=inherited)
    checked_idle = False
    while not budget.exhausted(receipt["items"], receipt["bytes"]):
        prior = dict(cursor)
        db_path, complete = _local_events_database_page(
            request, cursor, budget, receipt, workspace_exists=workspace_exists, directory_entry=directory_entry,
        )
        if complete:
            generation = lane_cycle_generation(cursor, wrapped=True)
            return {**receipt, "cursor": {"cycle_generation": generation}, "cycle_generation": generation,
                    "complete": not cursor.get("cycle_pending") and not receipt["errors"]}
        if db_path is None:
            break
        result = _maintain_local_events_database(request, db_path, prior, budget, receipt, age_before, idle)
        if result is not None:
            # 空闲库耗去本拍部分时间时，给后续库一拍完整预算。首库到期仍轮转，避免独占通道。
            if checked_idle and result.get("deferred_reason") == "budget_exhausted":
                return {**result, "cursor": prior}
            return result
        checked_idle = True
    if budget.exhausted(receipt["items"], receipt["bytes"]):
        receipt["deferred_reason"] = "budget_exhausted"
    return receipt


def _maintain_local_events_database(request, db_path, prior, budget, receipt, age_before, idle):
    """处理一个已发现的库，确认空闲后允许继续枚举。"""
    from ..contracts.storage_lane_budget import STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT
    from ..io.sqlite_scope import sqlite_connection_scope
    from ..local_storage import LocalStore

    cursor = receipt["cursor"]
    name = db_path.relative_to(request.home.owner_home_dir).as_posix()
    cycle_pending = bool(cursor.get("cycle_pending", False))
    cursor.update(after=name, phase="events", cycle_pending=cycle_pending)
    try:
        # 单个候选库复用短连接，避免构造和每批操作重复打开一遍旧库。
        with event_maintenance_slice(budget.deadline), sqlite_connection_scope(enabled=True):
            snapshot = _local_events_precheck(db_path, age_before)
            event_work = snapshot is not None and bool(snapshot[0] or snapshot[1])
            policy_gate = build_local_events_policy_gate(
                Path(request.home.owner_retention_json), now=request.now, age_before=age_before,
            )
            write = _local_events_write_gate(request, policy_gate)
            sealed = maintain_due_event_rotation(
                db_path.parent / "events.jsonl", config=request.config, now=request.now,
                identity=snapshot[4] if snapshot is not None else "", commit_gate=write,
            )
            cycle_pending = cycle_pending or sealed is not None
            receipt["cursor"]["cycle_pending"] = cycle_pending
            if event_maintenance_expired():
                receipt["backlog"] = snapshot[0] if snapshot is not None else 0
                raise _EventStepBudgetExhausted
            segment_work = False
            if snapshot is not None:
                segment_work = _local_events_extra_work(db_path, age_before)
            vacuum = {"performed": False}
            vacuum_work = snapshot is not None and bool(snapshot[3] or _local_store_vacuum_due(snapshot[2]))
            if vacuum_work and snapshot[2][0] == 0:
                reason = _local_store_conversion_deferral(
                    db_path, snapshot[2], allow_convert=request.commit is None)
                if reason is not None:
                    vacuum_work = False
                    vacuum["deferred_reason"] = reason
            initial_work = snapshot is None or event_work or vacuum_work or segment_work
            if initial_work:
                if event_maintenance_expired():
                    receipt["backlog"] = snapshot[0] if snapshot else 0
                    raise _EventStepBudgetExhausted
                # 旧库构造可能更新 schema；管理员在写入前重新核权，正常已就绪空库仍走只读预检。
                # schema 恢复 pending 时只保留原责任，不在有界通道构造中同步跑完整库。
                def open_store():
                    if event_maintenance_expired():
                        raise _EventStepBudgetExhausted
                    return LocalStore(db_path)

                token = _FTS_BATCH_LIMITS.set((budget.max_items, budget.max_bytes, budget.deadline))
                try:
                    store = write(open_store) if request.commit is not None else open_store()
                finally:
                    _FTS_BATCH_LIMITS.reset(token)
                deleted, mirrored, scanned, vacuum, after, segments_pending = _local_events_advance(
                    store, request, snapshot, budget, receipt,
                    idle=idle, segments_due=segment_work, age_before=age_before, commit_gate=write,
                )
                receipt.update(deleted_items=deleted, bytes=scanned,
                               freed_bytes=vacuum.get("released_pages", 0) * after[2][3])
                cycle_pending = cycle_pending or bool(
                    deleted or mirrored or segments_pending or vacuum.get("performed") or receipt["errors"])
                snapshot = after
            receipt["backlog"] = snapshot[0]
            pending = bool(snapshot[0] or snapshot[1] or snapshot[3] or _local_store_vacuum_due(snapshot[2]))
            cycle_pending = cycle_pending or pending
            if vacuum.get("deferred_reason") in {"busy", "budget_exhausted"}:
                cycle_pending = True
            if "deferred_reason" in vacuum:
                receipt["skipped"]["vacuum_deferred"] = 1
                receipt["deferred_reason"] = vacuum["deferred_reason"]
            cursor.update(phase="events" if pending else "vacuum", cycle_pending=cycle_pending)
            if event_maintenance_expired():
                raise _EventStepBudgetExhausted
            if not (initial_work or sealed is not None or pending or "deferred_reason" in vacuum):
                return None
    except _LocalEventsAdmissionError as exc:
        original = exc.__cause__
        raise original from original.__cause__
    except LocalEventsDeletionVetoed as veto:
        progress = veto.progress or {}
        committed = progress.get("deleted_db", 0)
        return {
            **receipt,
            "deleted_items": receipt["deleted_items"] + committed,
            "bytes": receipt["bytes"] + progress.get("scanned_bytes", 0),
            "backlog": max(0, receipt["backlog"] - committed),
            "cursor": prior,
            "complete": veto.reason in {"legal_hold", "legal_hold_task"},
            "deferred_reason": veto.reason,
        }
    except _EventStepBudgetExhausted:
        receipt["deferred_reason"] = "budget_exhausted"
        receipt["cursor"]["cycle_pending"] = True
    except BlockingIOError:
        receipt["deferred_reason"] = "event_store_lock_busy"
        receipt["cursor"]["cycle_pending"] = True
    except (sqlite3.Error, OSError) as exc:
        details = sqlite_error_details(exc)
        if isinstance(exc, sqlite3.OperationalError) and details.get("category") not in {"busy", "locked"}:
            raise
        reason = "busy" if details.get("category") in {"busy", "locked"} else "local_store_maintenance"
        if len(receipt["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
            receipt["errors"].append({"code": reason, "path": name})
        receipt["deferred_reason"] = reason
        receipt["cursor"]["cycle_pending"] = True
    return receipt


# LLM: pending只接受非空字符串ID数组；坏账拒绝继续删除，避免覆盖不可解释的恢复状态。
# 函数用途: 从同库metadata读取上次尚未从JSONL移除的精确事件ID。
def _read_pending_event_ids(conn) -> list[str]:
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (_EVENTS_PRUNE_PENDING_KEY,)).fetchone()
    if row is None:
        return []
    pending = json.loads(row[0])
    if not isinstance(pending, list) or any(not isinstance(item, str) or not item for item in pending):
        raise ValueError("invalid_events_prune_pending_ids")
    return list(dict.fromkeys(pending))


# LLM: 旧pending仅供消化；本拍按seq前缀删除，触发器保留的行不计入已删集。
# 函数用途: 准备有界SQL删除批次，不再新增逐行重写责任。
def _prepare_event_prune(conn, options):
    pending = _read_pending_event_ids(conn)
    selected, deleted = _delete_prunable_events(conn, *options)
    targets = list(dict.fromkeys([*pending, *sorted(deleted)]))
    # Cat3-R4：旧 pending 只迁移消化，新的 SQL 删除不再登记逐行重写责任。
    return selected, deleted, targets


# LLM: 清理失败不盖掉原始读取/同步/撤权异常；无主错误时清理失败照常传播，pending仍不清。
# 函数用途: 尽力删除本次暂存文件，并保留真正导致裁剪失败的异常身份。
def _discard_event_temp(temporary, primary):
    try:
        temporary.unlink(missing_ok=True)
    except BaseException:
        if primary is None:
            raise


def _count_event_prefix(conn, limit: int) -> int:
    """只核验有限基数，允许 SQLite 选择已有窄唯一索引，避免读取大 payload 表页。"""
    return conn.execute(
        "SELECT COUNT(*) FROM (SELECT event_id FROM events LIMIT ?)", (limit,),
    ).fetchone()[0]


# LLM: 只读当前事务中的events；时间相等时沿原timeline的seq定序，不以JSONL、显示时间或条数猜删除集合。
#   S2-1：按龄上限与按条数保留共用同一条 seq 连续前缀：一行要么在保护窗口之外且早于 before，要么早于 age_before；
#   遇到两条都不满足的第一行即停，绝不跳过中间的行。
# 函数用途: 选出不在最新保护窗口内（或已过按龄上限）、严格过期且至多max_delete条的事件ID。
def _select_prunable_event_ids(conn, before: float, keep_last: int, max_delete: int,
                               age_before: float | None = None, prefix=None) -> set[str]:
    # 按龄已过期的整批不受保护条数约束。遇到第一条只能按数量删除的记录才核实基数。
    surplus = None if keep_last else max_delete
    selected = set()
    for offset, (event_id, created_at) in enumerate(conn.execute(
        "SELECT event_id, created_at FROM events ORDER BY seq ASC LIMIT ?", (max_delete,),
    )):
        if age_before is None or created_at >= age_before:
            if created_at >= before:
                break
            if surplus is None and prefix is not None:
                from ..io.sqlite_lease import SQLiteConnectionLease

                # 每笔事务都换租约。底层连接仅比身份，查询始终走当笔租约。
                physical = conn._target if isinstance(conn, SQLiteConnectionLease) else conn
                version = conn.execute("PRAGMA data_version").fetchone()[0]
                if (prefix.get("connection") is physical and prefix["version"] == version
                        and prefix["changes"] == conn.total_changes):
                    surplus = prefix["remaining"]
                else:
                    surplus = _count_event_prefix(conn, keep_last + STEADY_STATE_EVENTS_MAX_DELETE) - keep_last
                # 只有本笔删满才会开始下一笔，写门和行的时间仍逐笔核对。
                prefix.update(connection=physical, version=version, changes=conn.total_changes + max_delete,
                              remaining=surplus - max_delete)
            elif surplus is None:
                surplus = _count_event_prefix(conn, keep_last + max_delete) - keep_last
            if offset >= surplus:
                break
        selected.add(event_id)
    return selected


# LLM: 同一维护事务端口，不另开写者；SQL提交后才进行独立的段级文件操作。普通路径可选带提交前策略写门。
# 函数用途: 提交一个可恢复事件维护步骤。
# 短事务先推进少量大事件，后续拍沿数据库已提交的 seq 前缀接续。
_EVENT_PRUNE_SQL_ROWS_PER_SLICE = 16


class _EventStepBudgetExhausted(Exception):
    """本拍已到期，已提交的前缀由 SQLite 保留。"""


def _event_step_transaction(store, operation, *, commit_gate=None, deadline: float | None = None):
    # 删除批次共享后台期限。批次提交后的续点落盘仍可在本次预算用完时完成。
    def expired():
        return deadline is not None and time.monotonic() >= deadline

    if expired():
        raise _EventStepBudgetExhausted
    with store._connection() as conn:
        if deadline is not None:
            conn.set_progress_handler(expired, 1000)
        try:
            conn.execute("BEGIN IMMEDIATE")

            def apply():
                if expired():
                    raise _EventStepBudgetExhausted
                result = operation(conn)
                if deadline is not None:
                    # 这一批 SQL 已全部完成，允许完成提交；到期后不再开始下一批。
                    conn.set_progress_handler(None, 0)
                conn.commit()
                return result

            return apply() if commit_gate is None else commit_gate(apply)
        finally:
            if deadline is not None:
                conn.set_progress_handler(None, 0)


_EVENT_STEP_TEMP_NAME = re.compile(r"\.events-prune-[a-zA-Z0-9_-]+\.step")


# LLM: 存量游标不再恢复逐行重写，SQL始终选择当次事务中的有界seq前缀。
# 函数用途: 沿同一事务准备本拍删除，旧恢复账交给段级步骤消化。
def _event_step_prepare(conn, options):
    return _prepare_event_prune(conn, options)


# LLM: 坏JSON或非对象按不可续扫（空dict）处理，由调用方从0重扫且保留pending；缺行返回None。
# 函数用途: 读取同库metadata中的流式维护游标。
def _read_event_step_job(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key='events_prune_cursor'").fetchone()
    if row is None:
        return None
    try:
        job = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    return job if isinstance(job, dict) else {}


# LLM: 临时文件只准原events目录中mkstemp的准确basename，nofollow单链接且0600；坏游标不能指向任意路径。
# 函数用途: 校验并打开原流式维护的暂存文件。
def _event_step_temp(store, job):
    name = job.get("temporary", "")
    if not isinstance(name, str) or _EVENT_STEP_TEMP_NAME.fullmatch(name) is None:
        raise ValueError("invalid event prune temporary")
    path = store.events_path.parent / name
    descriptor = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
        os.close(descriptor)
        raise ValueError("invalid event prune temporary shape")
    return path, descriptor


# LLM: 只检查封存段，活动JSONL不参与；旧游标只清理其校验过的字面临时路径。
# 函数用途: 过期整段并消化旧pending/游标，保留原分步回执结构。
def _event_jsonl_step(store, targets, max_bytes, *, age_before=None, commit_gate=None):
    with store._connection() as conn:
        job = _read_event_step_job(conn)
        pending = conn.execute("SELECT 1 FROM metadata WHERE key=?", (_EVENTS_PRUNE_PENDING_KEY,)).fetchone()
    result = _expire_event_segments(store, max_bytes, age_before=age_before, commit_gate=commit_gate)
    # 到期后保留旧镜像清理账，下片续查，不因本片 SQL 已提交而丢失责任。
    if event_maintenance_expired():
        result["complete"] = False
        return result
    if job is not None:
        write = (commit_gate or (lambda operation: operation()))
        # 只删除游标中通过原 basename 校验的那个临时文件，绝不按模式批量清理。
        _drop_event_step_temp(store, job, write)
    if job is not None or pending is not None:
        _event_step_transaction(store, lambda conn: _event_step_save(conn, None, targets), commit_gate=commit_gate)
    return result


# LLM: S2-1/Q-16/Q-17/Q-23：每段独立证明后才删除，`break` 只在遇到仍有活 ID 的段时作扫描优化；活动文件永不改写。
#   按龄：段尾仍在窗口内即保留；段尾已过期时在字节预算内流式续扫整段，全部早于窗口才删，
#   预算不足留给下轮、绝不按尾行放行。按量：manifest 同 DB 身份且逐行读完整段。
#   不可读或隔离失败的段置 complete=False、单独计入 failed_segments 并记录重验位置，ok 维持有库分支既有口径。
# 函数用途: 推进一拍封存段删除证明，返回原分步回执结构（另含按龄删除数、隔离数与操作失败数）。
def _expire_event_segments(store, max_bytes, *, age_before: float | None = None, commit_gate=None) -> dict:
    from ..contracts.storage_lane_budget import (
        STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
        STORAGE_LANE_SLICE_ENTRIES,
    )

    result = {
        "removed": 0, "removed_segments": 0, "removed_bytes": 0, "scanned_bytes": 0,
        "complete": True, "cursor": {}, "errors": [], "expired_by_age": 0,
        "quarantined_segments": 0, "failed_segments": 0,
    }
    paths = [path for path in iter_event_jsonl_paths(store.events_path) if path != store.events_path]
    segment_dir = event_segments_dir(store.events_path)
    write = (commit_gate or (lambda operation: operation()))
    unresolved: list[str] = []
    with store._connection() as conn:
        identity = read_events_db_identity(conn)
        saved = _read_segment_verify_cursor(conn)
        cursor = saved
        for path in paths:
            remaining = max_bytes - result["scanned_bytes"]
            if event_maintenance_expired() or remaining <= 0:
                result["complete"] = False
                break
            if segment_day(path.name) is None:
                continue
            try:
                state, position, expected_id = _segment_step(conn, path, identity, cursor, remaining, age_before, result)
            except EventSegmentCorrupt as error:
                result["scanned_bytes"] += getattr(error, "scanned_bytes", 0)
                if not _quarantine_event_segment(path, str(error), write, result):
                    result["complete"] = False
                    result["failed_segments"] += 1
                    unresolved.append(path.name)
                cursor = None if (cursor or {}).get("segment") == path.name else cursor
                continue
            except OSError:
                # 形状不符或读不出的对象保留现场，不阻塞其后的段，但必须标未完成并留重验位置。
                _append_segment_error(result, "event_segment_unreadable", path.name)
                result["complete"] = False
                result["failed_segments"] += 1
                unresolved.append(path.name)
                continue
            if state in {"expired", "absent"}:
                _unlink_event_segment(path, write, result, expected_identity=expected_id)
                result["expired_by_age"] += state == "expired"
                cursor = None if (cursor or {}).get("segment") == path.name else cursor
                continue
            if state == "changed":
                result["complete"] = False
                unresolved.append(path.name)
                cursor = None if (cursor or {}).get("segment") == path.name else cursor
                continue
            if state == "age_only":
                cursor = None if (cursor or {}).get("segment") == path.name else cursor
                continue
            cursor = position
            if state == "partial":
                result["complete"] = False
            break
        quarantine_details: dict = {}
        if event_maintenance_expired():
            result["complete"] = False
            removed, removed_bytes = 0, 0
        else:
            removed, removed_bytes = expire_quarantined_segments(
                segment_dir, age_before, write, details=quarantine_details,
            )
        if quarantine_details.get("changed"):
            result["complete"] = False
            for name in quarantine_details["changed"]:
                if len(result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
                    result["errors"].append({"code": "event_quarantine_identity_changed", "path": name})
        elif quarantine_details.get("deferred"):
            result["complete"] = False
    result["removed_segments"] += removed
    result["removed_bytes"] += removed_bytes
    result["expired_by_age"] += removed
    if cursor != saved:
        _event_step_transaction(store, lambda conn: _save_segment_verify_cursor(conn, cursor), commit_gate=commit_gate)
    if isinstance(cursor, dict) or unresolved:
        receipt_cursor = dict(cursor) if isinstance(cursor, dict) else {}
        if unresolved:
            receipt_cursor["retry_segments"] = unresolved[:STORAGE_LANE_SLICE_ENTRIES]
            receipt_cursor["resume_at"] = unresolved[0]
        result["cursor"] = receipt_cursor
    return result


# LLM: Q-16：段尾仍在窗口内即保留（大段只读尾窗）；段尾已过期时在余量内续扫整段，全部早于窗口才按龄删除，
#   预算不足返回 partial 留续点，不按尾行放行。整段证明只在维护车道做，封段写路径仍只读首尾窗口。
# 函数用途: 对一个封存段跑一步证明，返回 (expired | absent | age_only | live | partial | changed, 续读游标, 文件身份)。
def _segment_step(conn, path, identity, cursor, remaining, age_before, result):
    if segment_name_expired(segment_day(path.name), age_before):
        resuming = isinstance(cursor, dict) and cursor.get("kind") == "age_max" and cursor.get("segment") == path.name
        info, _file_id = segment_file_identity(path)
        # 预检只给 retained 或 scan：段尾行读不完时转入可续的整段扫描，不留原游标空转（R2-03）。
        age_state, scanned = segment_tail_precheck(path, info, remaining, age_before, resuming=resuming)
        result["scanned_bytes"] += scanned
        remaining -= scanned
        if age_state == "scan":
            age_state, age_pos, scanned, scan_id = scan_segment_max_created_at(
                path, cursor, remaining, age_before=age_before,
            )
            result["scanned_bytes"] += scanned
            remaining -= scanned
            if age_state == "expired":
                return "expired", None, scan_id
            if age_state == "partial":
                return "partial", age_pos, None
            if age_state == "changed":
                return "changed", None, None
        if isinstance(cursor, dict) and cursor.get("kind") == "age_max":
            cursor = None
    manifest = read_segment_manifest(path)
    if manifest is None or not identity or manifest["db_identity"] != identity:
        return "age_only", None, None
    if remaining <= 0:
        return "partial", cursor, None
    verify_cursor = None if isinstance(cursor, dict) and cursor.get("kind") == "age_max" else cursor
    state, position, scanned = verify_segment_absent(conn, path, manifest, identity, verify_cursor, remaining)
    result["scanned_bytes"] += scanned
    if state == "mismatch":
        return "age_only", None, None
    expected_id = None
    if state == "absent":
        _info, expected_id = segment_file_identity(path)
    return state, position, expected_id


# LLM: 游标只是续读位置，不是删除授权；坏JSON或非对象按无游标处理（从头读）。
# 函数用途: 读取同库metadata中的封存段按量证明游标。
def _read_segment_verify_cursor(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (EVENT_SEGMENT_VERIFY_KEY,)).fetchone()
    try:
        cursor = json.loads(row[0]) if row is not None else None
    except (TypeError, ValueError):
        return None
    return cursor if isinstance(cursor, dict) else None


# 函数用途: 在调用方的短写事务里保存或清除封存段按量证明游标。
def _save_segment_verify_cursor(conn, cursor):
    if cursor is None:
        conn.execute("DELETE FROM metadata WHERE key=?", (EVENT_SEGMENT_VERIFY_KEY,))
    else:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)",
                     (EVENT_SEGMENT_VERIFY_KEY, json.dumps(cursor, sort_keys=True)))


# LLM: 先删 manifest 再删段，写门内复核 (dev, ino, size, mtime_ns) 防止删除已替换的新段。
# 函数用途: 沿原写门删除一个已证明可删的封存段并计入回执。
def _unlink_event_segment(path, write, result, *, expected_identity=None):
    # 函数用途: 核对同一文件身份后先删 manifest 再删段并同步父目录，返回已删字节数。
    def remove():
        info = os.stat(path, follow_symlinks=False)
        if expected_identity is not None and (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
        ) != expected_identity:
            raise OSError("event segment changed before unlink")
        Path.unlink(event_segment_manifest_path(path), missing_ok=True)
        path.unlink()
        _sync_parent_directory(path)
        return info.st_size

    size = write(remove)
    result["removed_segments"] += 1
    result["removed_bytes"] += size


# 函数用途: 隔离一个内容无法证明的封存段，成功返回 True，失败记错误并返回 False 由调用方单列操作失败计数。
def _quarantine_event_segment(path, reason, write, result) -> bool:
    try:
        quarantine_segment(path, reason, write)
    except OSError:
        _append_segment_error(result, "event_segment_quarantine_failed", path.name)
        return False
    result["quarantined_segments"] += 1
    _append_segment_error(result, "event_segment_quarantined", path.name)
    return True


def _append_segment_error(result, code, name):
    from ..contracts.storage_lane_budget import STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT

    if len(result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
        result["errors"].append({"code": code, "path": name})


# LLM: 名字不符固定模式的不是本维护创建的文件，不碰；已被原子发表消费则无需清理；形状不符仍按原合同拒绝。
# 函数用途: 放弃旧游标时删除其暂存文件。
def _drop_event_step_temp(store, job, write):
    name = job.get("temporary")
    if not isinstance(name, str) or _EVENT_STEP_TEMP_NAME.fullmatch(name) is None:
        return
    try:
        temporary, descriptor = write(lambda: _event_step_temp(store, job))
    except FileNotFoundError:
        # 原子发表后、游标确认前崩溃：原pending仍在，按新源幂等重扫，不猜发表成功。
        return
    os.close(descriptor)
    write(lambda: _discard_event_temp(temporary, None))


# LLM: 完成态只消化旧pending/游标；新生产路径不再写部分逐行位置。
# 函数用途: 在短SQL事务里清理旧恢复账，保留原私有调用接口。
def _event_step_save(conn, job, targets):
    if job is None:
        conn.execute("DELETE FROM metadata WHERE key IN ('events_prune_cursor', ?)", (_EVENTS_PRUNE_PENDING_KEY,))
    else:
        conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('events_prune_cursor',?)", (json.dumps(job),))


# LLM: 调用方已BEGIN IMMEDIATE；每批900参数兼容SQLite变量上限，删除后重查避免触发器忽略的行被误清JSONL。
# 函数用途: 重核本批选择并删除，返回实际选择数量和真正从数据库消失的精确ID集合。
def _delete_prunable_events(conn, before: float, keep_last: int, max_delete: int,
                            age_before: float | None = None, prefix=None) -> tuple[int, set[str]]:
    selected = _select_prunable_event_ids(conn, before, keep_last, max_delete, age_before, prefix)
    identifiers, deleted = sorted(selected), set()
    for offset in range(0, len(identifiers), 900):
        batch = identifiers[offset:offset + 900]
        placeholders = ",".join("?" for _ in batch)
        conn.execute(f"DELETE FROM events WHERE event_id IN ({placeholders})", batch)
        remaining = {row[0] for row in conn.execute(
            f"SELECT event_id FROM events WHERE event_id IN ({placeholders})", batch)}
        deleted.update(set(batch) - remaining)
    return len(selected), deleted


# LLM: deleted_jsonl沿旧键返回封存段数，不再代表行数；不把跨介质partial伪装成全事务回滚。
# 函数用途: 生成有界事件裁剪的稳定公开回执。
def _event_prune_result(selected: int, deleted: int, removed: int, *, dry_run: bool = False) -> dict[str, int | bool]:
    return {"ok": True, "dry_run": dry_run, "selected": selected, "deleted_db": deleted, "deleted_jsonl": removed}


# LLM: 正文仅活于本批调用栈，持久manifest只存代次与摘要，不保存提交来源。
# 类用途: 将有界raw快照及任务fence传入同一次短事务。
@dataclass(frozen=True)
class _FtsRebuildSnapshot:
    columns: tuple
    rows: tuple
    state: tuple
    db_identity: tuple
    contents: tuple
    versions: tuple
    content_bytes: int
    job: Any = None
    mode: str = 'copy'
    selected: tuple = ()
    tokens: tuple = ()
    advance: int | None = None
    finished: bool = False
    directory: tuple = ()
    dirty: tuple = ()
    active_coverage: tuple | None = None
    directory_parts: tuple = ()
    publish_after_delta: bool = False


# LLM: 原schema摘要、FTS版本和pending继续参与CAS，附加真实records及捕获器结构，不把无关event当记录变化。
# 函数用途: 取得这次重建所依赖的实际库内结构状态。
def _read_rebuild_state(conn):
    rows = conn.execute(
        "SELECT key, value FROM metadata WHERE key IN (?, ?, ?) ORDER BY key",
        ("sqlite_schema_fingerprint", "records_fts_schema_version", "records_fts_rebuild_pending"),
    ).fetchall()
    names = ('records', 'records_fts', 'maintenance_fts_shadow',
             'maintenance_fts_retired_map', 'maintenance_fts_retired_map_id', *tuple(_fts_capture_sql()))
    definition = conn.execute(
        'SELECT type,name,sql FROM sqlite_master WHERE name IN ('
        + ','.join('?' for _ in names) + ') ORDER BY type,name', names).fetchall()
    return tuple(tuple(row) for row in [*rows, *definition])


# LLM: sqlite返回的每个标量原类型和值都比较，不将1/1.0、None、bytes/text或JSON字符串折叠。
# 函数用途: 判断两次完整SQL读取是否精确相同。
def _typed_rebuild_rows_equal(current, original):
    return (len(current) == len(original) and all(
        len(left) == len(right) and all(type(a) is type(b) and a == b for a, b in zip(left, right))
        for left, right in zip(current, original)))


# LLM: 仅同路径当前库文件身份用于拒绝换库，不把mtime变化或无关event当全文记录变化。
# 函数用途: 给单次重建记录真实数据库文件身份。
def _rebuild_db_identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


# LLM: 精确捕获原子正文writer的实际代次，缺失/断链也有明确事实；不以None表示稳定正文。
# 函数用途: 比较原读取前后及最后事务时的正文文件状态。
def _rebuild_body_version(path: Path):
    try:
        info = path.stat()
    except FileNotFoundError:
        try:
            link = path.lstat()
        except FileNotFoundError:
            return ("missing",)
        return ("missing_target", *_rebuild_stat_generation(link))
    return ("present", *_rebuild_stat_generation(info))


# LLM: 文件代次只做变化否定，摘要来自实际读取；不宣称防住任意恶意恢复元数据的外部写者。
# 函数用途: 取得原要求的dev/ino/size/mtime/ctime版本元组。
def _rebuild_stat_generation(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: 只统计并摘要原读取输入，不改变传给FTS的实际content值或原preview fallback类型。
# 函数用途: 为本次测试/快照记录实际读取正文的字节数与摘要输入。
def _rebuild_content_bytes(content):
    if isinstance(content, bytes):
        return content
    return str(content).encode("utf-8", "replace")


# 完整驱动的单文档准入上限，不是源文件大小或RSS上限；显式step可另选预算。
_FTS_SYNC_SINGLE_MAX_BYTES = 64 * 1024 * 1024
_FTS_BATCH_LIMITS = ContextVar('local_store_fts_batch_limits', default=None)
_FTS_JOB_SQL = """CREATE TABLE maintenance_fts_job (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    job_id TEXT NOT NULL, generation INTEGER NOT NULL, phase TEXT NOT NULL,
    cursor INTEGER, upper INTEGER, ack INTEGER NOT NULL, epoch INTEGER NOT NULL,
    copied INTEGER NOT NULL, verify_cursor INTEGER, verified_epoch INTEGER,
    verified_count INTEGER NOT NULL, directory TEXT, identity TEXT NOT NULL,
    state TEXT NOT NULL)"""
_FTS_DOCS_SQL = """CREATE TABLE maintenance_fts_docs (
    rid INTEGER PRIMARY KEY, record_id UNIQUE NOT NULL, path TEXT NOT NULL,
    version TEXT NOT NULL, digest TEXT NOT NULL, bytes INTEGER NOT NULL)"""
_FTS_DELTA_SQL = """CREATE TABLE maintenance_fts_delta (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
    rid INTEGER NOT NULL)"""
_FTS_DELTA_PENDING_SQL = """CREATE TABLE maintenance_fts_delta_pending (
    rid INTEGER PRIMARY KEY, seq INTEGER NOT NULL)"""
_FTS_RETIRED_MAP_SQL = """CREATE TABLE maintenance_fts_retired_map (
    fts_rid INTEGER PRIMARY KEY, job_id TEXT NOT NULL,
    epoch INTEGER NOT NULL, record_id NOT NULL)"""
_FTS_RETIRED_MAP_INDEX_SQL = """CREATE INDEX maintenance_fts_retired_map_id
    ON maintenance_fts_retired_map(job_id,epoch,record_id,fts_rid)"""
_FTS_TABLES = {'maintenance_fts_job': _FTS_JOB_SQL,
               'maintenance_fts_docs': _FTS_DOCS_SQL, 'maintenance_fts_delta': _FTS_DELTA_SQL,
               'maintenance_fts_retired_map': _FTS_RETIRED_MAP_SQL}
_FTS_PHASES = frozenset({'copy', 'delta', 'verify', 'map_gc', 'map', 'complete'})


# LLM: 初始化器只捕获OperationalError；延期维护不能变成功，也不包装撤权异常。
# 类用途: 明确标识空间、预算或不支持输入导致的维护延期。
class _FtsRebuildDeferred(sqlite3.OperationalError):
    pass


# LLM: 预算拒绝不推进cursor、不跳文档，不携带正文或提交来源。
# 类用途: 提供显式step和完整驱动都可检查的字节准入事实。
class _FtsByteBudget(_FtsRebuildDeferred):
    # LLM: 数量只描述本次准入，不能作完成或资源使用总量证明。
    # 函数用途: 保存所需字节、当前限额和拒绝阶段。
    def __init__(self, required_bytes, limit_bytes, stage):
        self.required_bytes, self.limit_bytes = int(required_bytes), int(limit_bytes)
        self.stage = stage
        super().__init__(f'fts {stage} deferred: required_bytes={self.required_bytes}, '
                         f'limit_bytes={self.limit_bytes}; single-document cap={_FTS_SYNC_SINGLE_MAX_BYTES}')


# LLM: 事务内至多256条；时间预算只在可中断的准入及循环边界生效，不是硬实时。
# 函数用途: 校验并收紧一拍重建资源预算。
def _fts_limits(max_rows, max_bytes, max_ms, max_records):
    if max_records is not None:
        if type(max_records) is not int or max_records <= 0:
            raise ValueError('max_records must be a positive integer')
        max_rows = min(max_rows, max_records)
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError('max_rows must be a positive integer')
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError('max_bytes must be a positive integer')
    if isinstance(max_ms, bool) or not math.isfinite(float(max_ms)) or float(max_ms) <= 0:
        raise ValueError('max_ms must be finite and positive')
    return min(max_rows, 256), max_bytes, time.monotonic() + float(max_ms) / 1000


# LLM: 取消对象仅本次栈内使用，不保存到Store或持久账本。
# 函数用途: 在写门外响应调用方取消。
def _fts_check_cancel(cancellation):
    if cancellation is not None:
        cancelled = cancellation if type(cancellation) is bool else cancellation.is_set()
        if cancelled:
            raise _FtsRebuildDeferred('fts rebuild cancelled; committed job retained')


# LLM: 仅旁锁进入失败转换延期，yield后的正文、SQL和CAS异常保持原身份；C出生仍走原门。
# 函数用途: 串行化重建维护者而不阻止搜索。
@contextmanager
def _fts_rebuild_lock(store):
    options = {'blocking': False}
    with ExitStack() as stack:
        try:
            stack.enter_context(locked_json_path(
                store.db_path.with_name(store.db_path.name + '.fts-rebuild'), **options))
        except BlockingIOError as exc:
            raise _FtsRebuildDeferred('fts rebuild deferred: maintenance lock busy') from exc
        yield


# LLM: C全部新写复用原端口，普通路径保持SQLite在前、事件锁由原叶取得的锁序。
# 函数用途: 执行零等待、失败不补新写的短事务。
def _fts_transaction(store, operation):
    with store._connection() as conn:
        conn.execute('PRAGMA busy_timeout=0')
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('BEGIN IMMEDIATE')
        result = operation(conn)
        conn.commit()
        return result


# LLM: 保留SQLite标量类型，浮点、BLOB与文本不可折叠。
# 函数用途: 编码有限结构fence供恢复后精确比较。
def _fts_pack(rows):
    return json.dumps([[(type(value).__name__,
        value.hex() if isinstance(value, (bytes, float)) else value) for value in row]
        for row in rows], ensure_ascii=True, separators=(',', ':'), allow_nan=False)


# LLM: 仅归一化DDL空白，不忽略列、约束或SQL内容。
# 函数用途: 比较维护器固定结构。
def _fts_sql_key(sql):
    return ' '.join(sql.strip().rstrip(';').split())


# LLM: 只接受已知三列的内部内容FTS5，不套用外部content表或未知布局。
# 函数用途: 从active真实声明提取同样的分词器配置。
def _fts_shadow_sql(conn):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='records_fts'").fetchone()
    declaration = row[0] if row else ''
    match = re.fullmatch(r'''CREATE\s+VIRTUAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?
        (?:"records_fts"|records_fts)\s+USING\s+fts5
        (\(\s*id\s+UNINDEXED\s*,\s*title\s*,\s*content\s*
        (?:,\s*tokenize\s*=\s*'(?:[^']|'')*'\s*)?\))\s*;?''', declaration, re.I | re.X)
    if match is None:
        raise _FtsRebuildDeferred('fts rebuild deferred: unsupported active FTS schema')
    from . import schema
    stored = schema._read_local_state(conn, schema._FTS_SCHEMA_VERSION_KEY)
    if schema._newer_fts_version(stored):
        raise _FtsRebuildDeferred('fts rebuild deferred: newer active FTS version')
    if stored != schema._FTS_SCHEMA_VERSION:
        # active仍是旧分词器；目标声明来自唯一schema，而不是复制旧布局后冒签新版本。
        return schema._FTS_TABLE_SQL.format(tokenizer=schema._FTS_TOKENIZE).replace(
            ' IF NOT EXISTS', '').replace('records_fts', 'maintenance_fts_shadow', 1)
    return 'CREATE VIRTUAL TABLE maintenance_fts_shadow USING fts5' + match.group(1)


# LLM: 最终目录fence仅覆盖规范受管原子writer，不把外部路径、链接视为同一协议。
# 函数用途: 验证单链接正文位于唯一files父目录或明确缺失。
def _fts_managed_path(store, row):
    record_id = row['id']
    if (not isinstance(record_id, str) or record_id in {'', '.', '..'}
            or any(char in record_id for char in ('/', '\\', '\x00'))):
        raise _FtsRebuildDeferred('fts rebuild deferred: unmanaged record body identity')
    path = Path(os.path.abspath(store._resolve_content_path(row['content_path'])))
    expected = (store._content_file(record_id), store._legacy_content_file(record_id))
    if (path not in tuple(Path(os.path.abspath(candidate)) for candidate in expected)
            and not store._is_digest_content_path(path)):
        raise _FtsRebuildDeferred('fts rebuild deferred: unmanaged body path')
    for directory in {store.files_dir, path.parent}:
        try:
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise _FtsRebuildDeferred('fts rebuild deferred: linked or non-directory body parent')
        except FileNotFoundError:
            return path
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _FtsRebuildDeferred('fts rebuild deferred: non-atomic or linked body source')
    return path


_RECORD_BUCKET_NAMES = frozenset(f"{number:02x}" for number in range(256))


def _record_bucket_directories(root):
    # 小目录只核现实存在的桶。存量平铺目录按固定额度探测，避免 FTS 每次扫全目录。
    limit = len(_RECORD_BUCKET_NAMES) + 1
    try:
        with os.scandir(root) as entries:
            names = [entry.name for entry in islice(entries, limit)]
    except FileNotFoundError:
        return ()
    candidates = (_RECORD_BUCKET_NAMES if len(names) == limit
                  else _RECORD_BUCKET_NAMES.intersection(names))
    return tuple(root / name for name in sorted(candidates))


def _fts_body_parent_version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return _rebuild_stat_generation(info)


def _fts_directory_parts(store):
    """沿已知分桶取有界目录代次，兼容旧的顶层文件和旧任务 fence。"""
    root = store.files_dir
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode):
        raise _FtsRebuildDeferred('fts rebuild deferred: linked files directory')
    parts = [('', _rebuild_stat_generation(root_info))]
    for directory in _record_bucket_directories(root):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise _FtsRebuildDeferred('fts rebuild deferred: linked or non-directory body parent')
        parts.append((directory.name, _rebuild_stat_generation(info)))
    if _rebuild_stat_generation(root.lstat()) != parts[0][1]:
        raise BlockingIOError('local_store_rebuild_content_directory_changed')
    return tuple(parts)


def _fts_directory(store, parts=None):
    parts = _fts_directory_parts(store) if parts is None else parts
    digest = hashlib.sha256()
    for name, generation in parts[1:]:
        digest.update(json.dumps((name, *generation)).encode())
    return (f"{store.files_dir.resolve()}:{digest.hexdigest()}", *parts[0][1])


_FTS_WITNESS_SQL = """CREATE TABLE maintenance_fts_verify_witness (
    name TEXT PRIMARY KEY, version TEXT NOT NULL) WITHOUT ROWID"""
_FTS_WITNESS_EPOCH = '@epoch'
_FTS_WITNESS_MAP_UPPER = '@map-upper'
_FTS_WITNESS_VERIFY_UPPER = '@verify-upper'


def _fts_witness_schema(conn):
    return conn.execute("SELECT type,sql FROM sqlite_master WHERE name='maintenance_fts_verify_witness'").fetchone()


def _fts_witness_available(conn):
    schema = _fts_witness_schema(conn)
    return (schema is not None and schema[0] == 'table'
            and _fts_sql_key(schema[1]) == _fts_sql_key(_FTS_WITNESS_SQL))


def _fts_witness_current(conn, job, parts):
    if not _fts_witness_available(conn):
        return False
    expected = ((_FTS_WITNESS_EPOCH, str(job['epoch'])),
                *((name, json.dumps(version)) for name, version in parts))
    current = conn.execute('SELECT name,version FROM maintenance_fts_verify_witness '
                           'WHERE name NOT IN (?,?) ORDER BY name LIMIT ?',
                           (_FTS_WITNESS_MAP_UPPER, _FTS_WITNESS_VERIFY_UPPER, len(expected) + 1))
    return tuple(tuple(row) for row in current) == tuple(sorted(expected))


def _fts_seed_witness(conn, job, parts):
    if not _fts_witness_available(conn):
        if _fts_witness_schema(conn) is not None:
            raise _FtsRebuildDeferred('invalid fts rebuild witness: table schema changed')
        conn.execute(_FTS_WITNESS_SQL)
    conn.execute('DELETE FROM maintenance_fts_verify_witness')
    top = conn.execute('SELECT MAX(rid) FROM maintenance_fts_docs').fetchone()[0]
    conn.executemany('INSERT INTO maintenance_fts_verify_witness VALUES(?,?)',
                     ((_FTS_WITNESS_EPOCH, str(job['epoch'])), (_FTS_WITNESS_VERIFY_UPPER, json.dumps(top)),
                      *((name, json.dumps(version)) for name, version in parts)))


def _fts_managed_write_begin(conn, name, before, after):
    inline = name is None and before is None and after is None
    if not inline and (before is None or after is None or before[:2] != after[:2] or name not in _RECORD_BUCKET_NAMES):
        return None
    from .schema import _FTS_REBUILD_PENDING_KEY, _read_local_state

    if _read_local_state(conn, _FTS_REBUILD_PENDING_KEY) != 'true' or not _fts_witness_available(conn):
        return None
    # 按原 SQLite 写锁序读变化代次，正文已在门外写完（短正文直接内联在库内，无目录代次变化）。
    conn.execute('UPDATE maintenance_fts_verify_witness SET version=version WHERE name=?', (_FTS_WITNESS_EPOCH,))
    job = conn.execute('SELECT job_id,epoch,verified_epoch,phase FROM maintenance_fts_job WHERE slot=1').fetchone()
    if job is None or job['phase'] not in {'verify', 'map_gc', 'map'}:
        return None
    if inline:
        row = conn.execute('SELECT version FROM maintenance_fts_verify_witness WHERE name=?', (_FTS_WITNESS_EPOCH,)).fetchone()
        if row is None or row[0] != str(job['epoch']):
            return None
        return job, None, None
    ledger = dict(conn.execute('SELECT name,version FROM maintenance_fts_verify_witness WHERE name IN (?,?)',
                               (_FTS_WITNESS_EPOCH, name)))
    if ledger.get(_FTS_WITNESS_EPOCH) != str(job['epoch']) or ledger.get(name) != json.dumps(before):
        return None
    return job, name, after


def _fts_managed_write_finish(conn, witness, record_id, fts_rid):
    if witness is None or fts_rid is None:
        return
    job, name, after = witness
    epoch = conn.execute('SELECT epoch FROM maintenance_fts_job WHERE slot=1').fetchone()[0]
    if epoch <= job['epoch']:
        return
    if job['phase'] == 'map':
        # 映射保留真实业务 ID，覆写仍与原维护事务采用相同的擦除规则。
        secure_delete = conn.execute('PRAGMA secure_delete').fetchone()[0]
        conn.execute('PRAGMA secure_delete=ON')
        try:
            conn.execute('DELETE FROM maintenance_fts_retired_map '
                         'WHERE job_id=? AND epoch=? AND record_id=?',
                         (job['job_id'], job['verified_epoch'], record_id))
            conn.execute('INSERT OR REPLACE INTO maintenance_fts_retired_map(fts_rid,job_id,epoch,record_id) '
                         'VALUES(?,?,?,?)', (fts_rid, job['job_id'], job['verified_epoch'], record_id))
        finally:
            conn.execute(f'PRAGMA secure_delete={secure_delete:d}')
    updates = [(str(epoch), _FTS_WITNESS_EPOCH)]
    if name is not None:
        updates.append((json.dumps(after), name))
    conn.executemany('UPDATE maintenance_fts_verify_witness SET version=? WHERE name=?', updates)


# LLM: copied来自持久文档计数，不是尝试次数，也不代表整个业务执行终态。
# 函数用途: 生成同一持久重建任务的真实进度回执。
def _fts_reply(job, status, progressed):
    return {'status': status, 'copied': int(job['copied']),
            'job_id': job['job_id'], 'progressed': bool(progressed)}


# LLM: BEFORE捕获REPLACE旧身份，AFTER捕获新rowid；所有UPDATE均进入同业务事务的delta。
# 函数用途: 建立持久变化捕获和影子即时擦除触发器。
def _fts_capture_sql(*, legacy=False):
    result = {}
    before_pending = '' if legacy else (' AND NOT EXISTS '
        '(SELECT 1 FROM maintenance_fts_delta_pending WHERE rid=q.rowid)')
    after_pending = '' if legacy else (' AND NOT EXISTS '
        '(SELECT 1 FROM maintenance_fts_delta_pending WHERE rid=NEW.rowid)')
    for suffix, event, condition, queue in (
        ('bi', 'BEFORE INSERT', 'record_id=NEW.id OR rid=NEW.rowid',
         'SELECT rowid AS rowid FROM records WHERE id=NEW.id OR rowid=NEW.rowid'),
        ('bu', 'BEFORE UPDATE', 'record_id=OLD.id OR record_id=NEW.id OR rid=OLD.rowid OR rid=NEW.rowid',
         'SELECT OLD.rowid AS rowid UNION SELECT NEW.rowid'),
        ('bd', 'BEFORE DELETE', 'record_id=OLD.id OR rid=OLD.rowid', 'SELECT OLD.rowid AS rowid'),
    ):
        name = 'maintenance_fts_' + suffix
        result[name] = f'''CREATE TRIGGER {name} {event} ON records BEGIN
            INSERT INTO maintenance_fts_delta(job_id,rid)
              SELECT j.job_id,q.rowid FROM maintenance_fts_job AS j,
              ({queue}) AS q WHERE j.slot=1 AND j.phase<>'complete'{before_pending};
            UPDATE maintenance_fts_job SET epoch=epoch+1,
              copied=copied-(SELECT COUNT(*) FROM maintenance_fts_docs WHERE {condition})
              WHERE slot=1 AND phase<>'complete';
            DELETE FROM maintenance_fts_shadow WHERE rowid IN
              (SELECT rid FROM maintenance_fts_docs WHERE {condition});
            DELETE FROM maintenance_fts_docs WHERE {condition};
        END'''
    for suffix, event in (('ai', 'AFTER INSERT'), ('au', 'AFTER UPDATE')):
        name = 'maintenance_fts_' + suffix
        result[name] = f'''CREATE TRIGGER {name} {event} ON records BEGIN
            INSERT INTO maintenance_fts_delta(job_id,rid)
              SELECT job_id,NEW.rowid FROM maintenance_fts_job WHERE slot=1 AND phase<>'complete'{after_pending};
            UPDATE maintenance_fts_job SET epoch=epoch+1 WHERE slot=1 AND phase<>'complete';
        END'''
    if not legacy:
        # 只登记启用后到达的变化。旧队列仍由原序号游标原地消费，无需扫描建索引。
        for suffix, event, action in (
            ('delta_note', 'AFTER INSERT',
             'INSERT INTO maintenance_fts_delta_pending(rid,seq) VALUES(NEW.rid,NEW.seq)'),
            ('delta_ack', 'AFTER DELETE',
             'DELETE FROM maintenance_fts_delta_pending WHERE rid=OLD.rid AND seq=OLD.seq'),
        ):
            name = 'maintenance_fts_' + suffix
            result[name] = f'CREATE TRIGGER {name} {event} ON maintenance_fts_delta BEGIN {action}; END'
    return result


# LLM: 退休id为UNINDEXED，先查带job/epoch/record_id索引的映射再按真实旧rowid擦除。
# 函数用途: 生成覆盖INSERT、UPDATE、DELETE及REPLACE旧身份的退休防护。
def _fts_retired_sql():
    result = {}
    for suffix, event, identifiers in (
        ('ri', 'BEFORE INSERT', 'SELECT NEW.id UNION SELECT id FROM records WHERE rowid=NEW.rowid'),
        ('ru', 'BEFORE UPDATE', 'SELECT OLD.id UNION SELECT NEW.id UNION SELECT id FROM records WHERE rowid=NEW.rowid'),
        ('rd', 'BEFORE DELETE', 'SELECT OLD.id'),
    ):
        name = 'maintenance_fts_' + suffix
        predicate = f'''job_id=(SELECT job_id FROM maintenance_fts_job WHERE slot=1)
            AND epoch=(SELECT verified_epoch FROM maintenance_fts_job WHERE slot=1)
            AND record_id IN ({identifiers})'''
        result[name] = f'''CREATE TRIGGER {name} {event} ON records BEGIN
            DELETE FROM maintenance_fts_retired WHERE rowid IN
              (SELECT fts_rid FROM maintenance_fts_retired_map
               INDEXED BY maintenance_fts_retired_map_id WHERE {predicate});
            DELETE FROM maintenance_fts_retired_map WHERE {predicate};
        END'''
    return result


def _fts_pending_delta_schema(conn):
    return conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                        "AND name='maintenance_fts_delta_pending'").fetchone()


def _fts_capture_matches(actual, expected):
    return actual.keys() == expected.keys() and all(
        _fts_sql_key(actual[name]) == _fts_sql_key(sql) for name, sql in expected.items()
    )


def _fts_has_legacy_capture(conn):
    """只在 _fts_job 已核验的在途任务上识别旧捕获器。"""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                        "AND name='maintenance_fts_delta_note'").fetchone() is None


# LLM: 坏DDL、缺表及捕获器漂移不允许静默接管，不丢弃旧job。
# 函数用途: 核对维护布局和单槽持久任务。
def _fts_job(conn):
    exists = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='maintenance_fts_job'").fetchone()
    if exists is None:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'maintenance_fts_*' LIMIT 1").fetchone():
            raise _FtsRebuildDeferred('invalid fts rebuild job: orphan maintenance objects')
        return None
    for name, expected in _FTS_TABLES.items():
        row = conn.execute('SELECT sql FROM sqlite_master WHERE type=\'table\' AND name=?', (name,)).fetchone()
        if row is None or _fts_sql_key(row[0]) != _fts_sql_key(expected):
            raise _FtsRebuildDeferred('invalid fts rebuild job: maintenance schema changed')
    rows = conn.execute('SELECT * FROM maintenance_fts_job ORDER BY slot LIMIT 2').fetchall()
    index = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='maintenance_fts_retired_map_id'").fetchone()
    if index is None or _fts_sql_key(index[0]) != _fts_sql_key(_FTS_RETIRED_MAP_INDEX_SQL):
        raise _FtsRebuildDeferred('invalid fts rebuild job: retirement map index changed')
    if len(rows) != 1:
        raise _FtsRebuildDeferred('invalid fts rebuild job: slot count')
    job = dict(rows[0])
    integers = ('slot', 'generation', 'ack', 'epoch', 'copied', 'verified_count')
    if (any(type(job[key]) is not int or job[key] < 0 for key in integers)
            or job['slot'] != 1 or job['generation'] < 1 or job['phase'] not in _FTS_PHASES
            or not isinstance(job['job_id'], str) or re.fullmatch('[0-9a-f]{32}', job['job_id']) is None):
        raise _FtsRebuildDeferred('invalid fts rebuild job: fields')
    for key in ('cursor', 'upper', 'verify_cursor', 'verified_epoch'):
        if job[key] is not None and type(job[key]) is not int:
            raise _FtsRebuildDeferred('invalid fts rebuild job: cursor')
    if job['cursor'] is not None and (job['upper'] is None or job['cursor'] > job['upper']):
        raise _FtsRebuildDeferred('invalid fts rebuild job: upper bound')
    try:
        identity = json.loads(job['identity'])
        state = json.loads(job['state'])
        directory = None if job['directory'] is None else json.loads(job['directory'])
    except (TypeError, ValueError) as exc:
        raise _FtsRebuildDeferred('invalid fts rebuild job: encoded fence') from exc
    if (not isinstance(identity, list) or len(identity) != 2
            or any(type(value) is not int for value in identity) or not isinstance(state, list)
            or (directory is not None and (not isinstance(directory, list) or len(directory) != 6))):
        raise _FtsRebuildDeferred('invalid fts rebuild job: fence shape')
    if job['phase'] in {'verify', 'map_gc', 'map'} and (directory is None or job['verified_epoch'] is None):
        raise _FtsRebuildDeferred('invalid fts rebuild job: verification fence')
    pending = _fts_pending_delta_schema(conn)
    if pending is not None and _fts_sql_key(pending[0]) != _fts_sql_key(_FTS_DELTA_PENDING_SQL):
        raise _FtsRebuildDeferred('invalid fts rebuild job: pending delta schema changed')
    retired = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_fts_retired'").fetchone() is not None
    shadow = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='maintenance_fts_shadow'").fetchone()
    if job['phase'] == 'complete':
        if shadow is not None:
            raise _FtsRebuildDeferred('invalid fts rebuild job: completed shadow')
        expected_triggers = _fts_retired_sql() if retired else {}
    else:
        if retired or shadow is None:
            raise _FtsRebuildDeferred('invalid fts rebuild job: generation tables')
        if _fts_sql_key(shadow[0]) != _fts_sql_key(_fts_shadow_sql(conn)):
            raise _FtsRebuildDeferred('invalid fts rebuild job: shadow schema')
        expected_triggers = _fts_capture_sql(legacy=pending is None)
    actual = {row[0]: row[1] for row in conn.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'maintenance_fts_*'")}
    if not _fts_capture_matches(actual, expected_triggers):
        # 完整的旧捕获器仍以原 delta 流为准。仅准许同名同结构的空去重表。
        if (job['phase'] == 'complete' or pending is None
                or not _fts_capture_matches(actual, _fts_capture_sql(legacy=True))
                or conn.execute("SELECT 1 FROM maintenance_fts_delta_pending LIMIT 1").fetchone() is not None):
            raise _FtsRebuildDeferred('invalid fts rebuild job: capture triggers changed')
    return job


@contextmanager
def _fts_downgrade_gate(store):
    from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out
    from ..runtime_db.recovery_guard import runtime_db_generation_guard
    from .records import _derived_lock_path

    require_plain_sqlite_files(store.db_path, beneath=store.db_path.parent)
    with (locked_json_path(_derived_lock_path(store), blocking=False), _fts_rebuild_lock(store),
          runtime_db_generation_guard(store.db_path, exclusive=True, create_intent=False)):
        # 调用方须排除新的外部 SQLite 连接；这里拒绝已有非产品客户端。
        with sqlite_connections_locked_out(store.db_path):
            pass
        yield


def _fts_metadata_fingerprint(state, replacement):
    """仅替换 SQLite 结构摘要这一行，保留所有真实表、触发器和 FTS 状态围栏。"""
    match = [row for row in state if len(row) == 2 and row[0] == "sqlite_schema_fingerprint"]
    if (len(match) != 1 or not isinstance(match[0][1], str)
            or re.fullmatch(r"[0-9a-f]{64}", match[0][1]) is None):
        raise _FtsRebuildDeferred("fts rebuild deferred: invalid sqlite schema fingerprint fence")
    return tuple((row[0], replacement) if row == match[0] else row for row in state)


def _fts_downgrade_receipt(
    status: str,
    code: str,
    next_action: str,
    *,
    changed: bool = False,
    job_id: str | None | EllipsisType = ...,
    retired_markers: int | EllipsisType = ...,
    generation: int | EllipsisType = ...,
    phase: str | EllipsisType = ...,
    cursor: int | None | EllipsisType = ...,
    processed: int | EllipsisType = ...,
    required_bytes: int | EllipsisType = ...,
    limit_bytes: int | EllipsisType = ...,
    error_type: str | EllipsisType = ...,
    detail: str | EllipsisType = ...,
    sqlite_category: str | None | EllipsisType = ...,
) -> dict:
    # 空值可以是已核实的结果，只有未提供的字段才从回执中省略。
    facts = {
        "job_id": job_id,
        "retired_markers": retired_markers,
        "generation": generation,
        "phase": phase,
        "cursor": cursor,
        "processed": processed,
        "required_bytes": required_bytes,
        "limit_bytes": limit_bytes,
        "error_type": error_type,
        "detail": detail,
        "sqlite_category": sqlite_category,
    }
    return {
        "status": status,
        "ready": status == "ready",
        "code": code,
        "effect_outcome": "committed" if changed else "not_started",
        "next_action": next_action,
        **{key: value for key, value in facts.items() if value is not ...},
    }


def _fts_downgrade_step(store, conn, target_fingerprint, expected_job_id, max_rows, *, target="1203"):
    job = _fts_job(conn)
    current_id = job["job_id"] if job is not None else None
    if expected_job_id is not None and expected_job_id != current_id:
        return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_JOB_CHANGED",
            "当前重建任务已改变。核对回执中的 job_id 后，明确重新开始回退准备。", job_id=current_id)
    if job is None:
        return _fts_downgrade_receipt("ready", "FTS_DOWNGRADE_NO_JOB",
            "没有在途 FTS 重建。保持所有写端停止，继续核对其他存储域。")
    phase, schema = job["phase"], _fts_pending_delta_schema(conn)
    if phase != "complete":
        if tuple(json.loads(job["identity"])) != _rebuild_db_identity(store.db_path):
            raise _FtsRebuildDeferred("fts downgrade deferred: current database identity differs from stored job")
        state = _read_rebuild_state(conn)
        target_state = _fts_metadata_fingerprint(state, target_fingerprint)
        if job["state"] not in {_fts_pack(state), _fts_pack(target_state)}:
            raise _FtsRebuildDeferred("fts downgrade deferred: current structure differs from stored job")
    witness = _fts_witness_schema(conn)
    if witness is not None and not _fts_witness_available(conn):
        raise _FtsRebuildDeferred("fts downgrade deferred: verification witness schema changed")
    if witness is not None and len(conn.execute(
            "SELECT 1 FROM maintenance_fts_verify_witness LIMIT ?", (len(_RECORD_BUCKET_NAMES) + 5,)
    ).fetchall()) > len(_RECORD_BUCKET_NAMES) + 4:
        raise _FtsRebuildDeferred("fts downgrade deferred: too many verification witnesses")

    if schema is not None:
        # 只移除去重索引。原始 delta 流、ack、影子正文和当前检索索引全保留。
        selected = tuple(row[0] for row in conn.execute(
            "SELECT rid FROM maintenance_fts_delta_pending ORDER BY rid LIMIT ?", (max_rows,)))
        if selected:
            conn.execute("DELETE FROM maintenance_fts_delta_pending WHERE rid<=?", (selected[-1],))
            return _fts_downgrade_receipt("retry", "FTS_DOWNGRADE_MORE_MARKERS",
                "保持所有写端停止，使用同一 job_id 继续下一片。",
                changed=True, job_id=current_id, retired_markers=len(selected))
    changed = schema is not None or witness is not None
    if phase != "complete":
        if schema is not None and not _fts_has_legacy_capture(conn):
            for name in _fts_capture_sql():
                conn.execute("DROP TRIGGER " + name)
            for statement in _fts_capture_sql(legacy=True).values():
                conn.execute(statement)
        target_state = _fts_metadata_fingerprint(_read_rebuild_state(conn), target_fingerprint)
        if phase in {"verify", "map_gc", "map"}:
            _fts_update(conn, phase="delta", verify_cursor=None, verified_count=0, verified_epoch=None, directory=None)
            changed = True
        target_state = _fts_pack(target_state)
        if job["state"] != target_state:
            conn.execute("UPDATE maintenance_fts_job SET state=?, generation=generation+1 WHERE slot=1",
                         (target_state,))
            changed = True
    if schema is not None:
        conn.execute("DROP TABLE maintenance_fts_delta_pending")
    if witness is not None:
        conn.execute("DROP TABLE maintenance_fts_verify_witness")
    current = _fts_job(conn)
    return _fts_downgrade_receipt("ready", f"FTS_DOWNGRADE_{target}_PREPARED",
        f"保持所有写端停止。用已核验的 {target} 解释器重开同一库并验证一个维护片及写后检索。",
        changed=changed, job_id=current_id, generation=current["generation"], phase=current["phase"])


def _fts_migrate_delta(store, expected):
    def operation(conn):
        job = _fts_job(conn)
        if not _fts_same_job(job, expected) or not _fts_has_legacy_capture(conn):
            raise BlockingIOError('local_store_rebuild_snapshot_changed')
        state = _read_rebuild_state(conn)
        if _fts_pack(state) != job['state']:
            # 1117 首次由新版打开、及目标 SQLite ABI 差异只允许改结构摘要，不放松其它围栏。
            try:
                saved = json.loads(job['state'])
                previous = next(row[1][1] for row in saved if row[0] == ['str', 'sqlite_schema_fingerprint'])
                rebased = _fts_metadata_fingerprint(state, previous)
            except (IndexError, StopIteration, TypeError, ValueError) as exc:
                raise _FtsRebuildDeferred('fts rebuild deferred: invalid prior sqlite structure fence') from exc
            if _fts_pack(rebased) != job['state']:
                raise _FtsRebuildDeferred('fts rebuild deferred: stored structure fence changed')
        if tuple(json.loads(job['identity'])) != _rebuild_db_identity(store.db_path):
            raise _FtsRebuildDeferred('fts rebuild deferred: database identity differs from stored job')
        if _fts_pending_delta_schema(conn) is None:
            conn.execute(_FTS_DELTA_PENDING_SQL)
        for name in _fts_capture_sql(legacy=True):
            conn.execute('DROP TRIGGER ' + name)
        for statement in _fts_capture_sql().values():
            conn.execute(statement)
        conn.execute('UPDATE maintenance_fts_job SET state=?, generation=generation+1 WHERE slot=1',
                     (_fts_pack(_read_rebuild_state(conn)),))
    _fts_transaction(store, operation)


# LLM: 每个任务SQLite标量的类型和值均参与CAS，不只比较条数或hash。
# 函数用途: 判断本批任务fence是否仍是同一代。
def _fts_same_job(current, expected):
    return (current is expected if current is None or expected is None else
            current.keys() == expected.keys() and _typed_rebuild_rows_equal(
                (tuple(current.values()),), (tuple(expected.values()),)))


# LLM: 只更新固定状态字段并递增持久代次，参数不携带正文或提交来源。
# 函数用途: 原子推进任务状态。
def _fts_update(
    conn: sqlite3.Connection, *, phase: str | EllipsisType = ...,
    cursor: int | None | EllipsisType = ..., ack: int | EllipsisType = ...,
    copied: int | EllipsisType = ..., verify_cursor: int | None | EllipsisType = ...,
    verified_epoch: int | None | EllipsisType = ..., verified_count: int | EllipsisType = ...,
    directory: str | None | EllipsisType = ...,
) -> None:
    # 省略字段不改旧值；显式None仍须写SQL NULL，不能当作未提供。
    changes = {key: value for key, value in {
        'phase': phase, 'cursor': cursor, 'ack': ack, 'copied': copied,
        'verify_cursor': verify_cursor, 'verified_epoch': verified_epoch,
        'verified_count': verified_count, 'directory': directory,
    }.items() if value is not ...}
    assignments = [f'{key}=?' for key in changes]
    conn.execute('UPDATE maintenance_fts_job SET '
                 + ','.join([*assignments, 'generation=generation+1'])
                 + ' WHERE slot=1', tuple(changes.values()))


# LLM: dbstat取active实际backing页，不可用时保守取DB及WAL上界；无法估算不降成零。
# 函数用途: 在影子DDL和pending改变前预检至少1.2倍可用空间。
def _fts_check_space(store):
    estimate = page_bound = None
    with store._connection() as conn:
        _fts_shadow_sql(conn)
        try:
            page_bound = int(conn.execute('PRAGMA page_size').fetchone()[0]) * int(conn.execute('PRAGMA page_count').fetchone()[0])
        except sqlite3.Error:
            pass
        # 整库页数是影子FTS的保守上界；dbstat SUM会遍历索引全部页，不能藏在有界首拍。
        estimate = page_bound
    if estimate is None:
        try:
            database = store.db_path.stat().st_size
            try:
                wal = Path(str(store.db_path) + '-wal').stat().st_size
            except FileNotFoundError:
                wal = 0
            estimate = max(database + wal, page_bound or 0)
        except OSError as exc:
            raise _FtsRebuildDeferred('fts rebuild space estimate unavailable') from exc
        if estimate <= 0:
            raise _FtsRebuildDeferred('fts rebuild space estimate unavailable')
    try:
        info = os.statvfs(store.db_path.parent)
        free = int(info.f_bavail) * int(info.f_frsize)
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        raise _FtsRebuildDeferred('fts rebuild free space unavailable') from exc
    if free < 0 or 5 * free < 6 * estimate:
        raise _FtsRebuildDeferred('insufficient space for shadow FTS rebuild')


# LLM: 任务、rowid固定上界、捕获器和pending同事务建立，不先扫描全库或清空active。
# 函数用途: 开始新任务或在上一代回收完毕后更换任务。
def _fts_start(store, expected):
    identity = _rebuild_db_identity(store.db_path)
    job_id = uuid.uuid4().hex

    # LLM: C仍沿原写叶；空间预检在门外，门内仅固定DDL和常量状态。
    # 函数用途: 原子安装持久任务、影子和变化捕获器。
    def operation(conn):
        current = _fts_job(conn)
        if not _fts_same_job(current, expected) or _rebuild_db_identity(store.db_path) != identity:
            raise BlockingIOError('local_store_rebuild_snapshot_changed')
        shadow_sql = _fts_shadow_sql(conn)
        if current is None:
            for statement in _FTS_TABLES.values():
                conn.execute(statement)
            conn.execute(_FTS_RETIRED_MAP_INDEX_SQL)
            generation = 1
        else:
            if current['phase'] != 'complete':
                raise BlockingIOError('local_store_rebuild_job_in_progress')
            if (conn.execute('SELECT 1 FROM maintenance_fts_docs LIMIT 1').fetchone()
                    or conn.execute('SELECT 1 FROM maintenance_fts_delta LIMIT 1').fetchone()
                    or conn.execute('SELECT 1 FROM maintenance_fts_retired_map LIMIT 1').fetchone()
                    or conn.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_fts_retired'").fetchone()):
                raise BlockingIOError('local_store_rebuild_retirement_pending')
            generation = current['generation'] + 1
            conn.execute('DELETE FROM maintenance_fts_job WHERE slot=1')
        if _fts_pending_delta_schema(conn) is None:
            conn.execute(_FTS_DELTA_PENDING_SQL)
        conn.execute(shadow_sql)
        upper = conn.execute('SELECT MAX(rowid) FROM records').fetchone()[0]
        conn.execute('INSERT INTO maintenance_fts_job'
            '(slot,job_id,generation,phase,cursor,upper,ack,epoch,copied,'
            'verify_cursor,verified_epoch,verified_count,directory,identity,state)'
            " VALUES(1,?,?,'copy',NULL,?,0,0,0,NULL,NULL,0,NULL,?,'[]')",
            (job_id, generation, upper, json.dumps(identity)))
        for statement in _fts_capture_sql().values():
            conn.execute(statement)
        from .schema import _remember_fts_active_coverage
        _remember_fts_active_coverage(conn)
        conn.execute("INSERT INTO metadata(key,value) VALUES('records_fts_rebuild_pending','true') "
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value')
        conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?, 'false')", (FTS_ROWID_ALIGNED_KEY,))
        conn.execute('UPDATE maintenance_fts_job SET state=? WHERE slot=1',
                     (_fts_pack(_read_rebuild_state(conn)),))
    _fts_transaction(store, operation)
    store._fts_needs_rebuild = True


# 完整列、值和 SQLite 类型均参与 CAS，空批也需要返回列名。
def _fts_rows(conn, select, parameters=()):
    cursor = conn.execute(select, parameters)
    return tuple(column[0] for column in cursor.description), tuple(tuple(row) for row in cursor)


def _fts_rows_for_ids(conn, select, key, identifiers):
    if not identifiers:
        return _fts_rows(conn, select + ' WHERE 0')
    placeholders = ','.join('?' for _ in identifiers)
    return _fts_rows(conn, f'{select} WHERE {key} IN ({placeholders}) ORDER BY {key}', tuple(identifiers))


# 初始 cursor 使用 NULL，负 rowid 和 0 均合法。省略上界与记录到 NULL 上界有不同的窗口语义。
def _fts_window(conn, select, probe, key, after, upper, limit):
    bounds, parameters = [], []
    if after is not None:
        bounds.append(f'{key}>?')
        parameters.append(after)
    if upper is not ...:
        bounds.append(f'{key}<=?')
        parameters.append(upper)
    where = ' WHERE ' + ' AND '.join(bounds) if bounds else ''
    columns, rows = _fts_rows(conn, f'{select}{where} ORDER BY {key} LIMIT ?', (*parameters, limit))
    if not rows:
        return columns, rows, True
    tail, parameters = f' WHERE {key}>?', (rows[-1][0],)
    if upper is not ...:
        tail += f' AND {key}<=?'
        parameters += (upper,)
    more = conn.execute(probe + tail + ' LIMIT 1', parameters).fetchone()
    return columns, rows, more is None


_FTS_RECORD_ROWS = 'SELECT rowid AS __fts_rowid__,* FROM records'
_FTS_MANIFEST_ROWS = 'SELECT * FROM maintenance_fts_docs'


def _fts_document_rows(conn, identifiers, *, manifest=False):
    select, key = (_FTS_MANIFEST_ROWS, 'rid') if manifest else (_FTS_RECORD_ROWS, 'rowid')
    return _fts_rows_for_ids(conn, select, key, identifiers)


# 映射使用真实旧 active rowid，回收表与文档 manifest 采用各自独立的键。
def _fts_map_rows(conn, *, identifiers=None, after=None, limit=None, cleanup=False, upper=...):
    if cleanup:
        select, key = 'SELECT * FROM maintenance_fts_retired_map', 'fts_rid'
    else:
        select, key = 'SELECT rowid AS fts_rid,id AS record_id FROM records_fts', 'rowid'
    if identifiers is not None:
        return _fts_rows_for_ids(conn, select, key, identifiers)
    return _fts_window(conn, select, select, key, after, upper, limit)


def _fts_witness_upper(conn, name):
    if not _fts_witness_available(conn):
        return ...
    row = conn.execute('SELECT version FROM maintenance_fts_verify_witness WHERE name=?', (name,)).fetchone()
    if row is None:
        return ...
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise _FtsRebuildDeferred('invalid fts rebuild witness: upper rowid encoding') from exc
    if value is not None and type(value) is not int:
        raise _FtsRebuildDeferred('invalid fts rebuild witness: upper rowid type')
    return value


def _fts_delta_window(conn, job, max_rows):
    return tuple(tuple(row) for row in conn.execute(
        'SELECT seq,rid FROM maintenance_fts_delta WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?',
        (job['job_id'], job['ack'], max_rows)))


# LLM: stat、正文、摘要与映射读取均在门外，保留原读取叶及preview语义。
# 函数用途: 准备基线、delta、manifest或退休映射的完整有限批次。
def _fts_prepare(store):
    limits = _FTS_BATCH_LIMITS.get()
    if limits is None:
        limits = _fts_limits(256, 8 * 1024 * 1024, 1000, None)
    identity = _rebuild_db_identity(store.db_path)
    directory_parts = _fts_directory_parts(store)
    directory = _fts_directory(store, directory_parts)
    with store._connection() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        return _fts_prepare_in(store, conn, limits, identity, directory_parts, directory)


def _fts_prepare_in(store, conn, limits, identity, directory_parts, directory):
    max_rows, max_bytes, deadline = limits
    tokens, publish_after_delta = (), False
    job = _fts_job(conn)
    state = _read_rebuild_state(conn)
    from .schema import _FTS_ACTIVE_COMPLETE_KEY, _read_local_state
    coverage = (_read_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY),)
    if job is not None and job['phase'] != 'complete':
        if _fts_pack(state) != job['state'] or json.loads(job['identity']) != list(identity):
            raise _FtsRebuildDeferred('fts rebuild deferred: stored structure fence changed')
        mode = job['phase']
    else:
        # 直接调用旧准备接口仍读取真实正文，但不创建维护任务。
        job, mode = None, 'copy'
    if mode == 'copy':
        bounds = job if job is not None else {'cursor': None,
            'upper': conn.execute('SELECT MAX(rowid) FROM records').fetchone()[0]}
        columns, candidates, finished = _fts_window(
            conn, _FTS_RECORD_ROWS, 'SELECT 1 FROM records', 'rowid',
            bounds['cursor'], bounds['upper'], max_rows)
    elif mode != 'delta':
        unchanged = (job['verified_epoch'] == job['epoch']
                     and tuple(json.loads(job['directory'])) == directory)
        tracked = _fts_witness_current(conn, job, directory_parts)
        if not unchanged and not tracked:
            mode = 'rewind' if job['verified_epoch'] != job['epoch'] else 'restart'
            columns, candidates, finished = (), (), True
        else:
            if mode in {'map_gc', 'map'}:
                columns, candidates, finished = _fts_map_rows(conn,
                    after=job['verify_cursor'] if mode == 'map' else None,
                    limit=max_rows, cleanup=mode == 'map_gc',
                    upper=_fts_witness_upper(conn, _FTS_WITNESS_MAP_UPPER) if mode == 'map' else ...)
            else:
                columns, candidates, finished = _fts_window(
                    conn, _FTS_MANIFEST_ROWS, 'SELECT 1 FROM maintenance_fts_docs', 'rid',
                    job['verify_cursor'], _fts_witness_upper(conn, _FTS_WITNESS_VERIFY_UPPER), max_rows)
            # 代次只随已提交维护片前进；交替核验/映射和增量，发表前优先消尽尾部。
            if tracked and (job['generation'] % 2 == 0 or mode == 'map' and finished):
                tokens = _fts_delta_window(conn, job, max_rows)
                if tokens:
                    if mode == 'map' and finished and candidates:
                        # 先提交最后一批映射，再在同一写事务内收尾增量并发表。
                        finished = False
                    else:
                        publish_after_delta = mode == 'map' and not candidates
                        mode = 'delta_live'
    if mode in {'delta', 'delta_live'}:
        if mode == 'delta':
            tokens = _fts_delta_window(conn, job, max_rows)
        columns, candidates = _fts_document_rows(conn, tuple(dict.fromkeys(row[1] for row in tokens)))
        finished = not tokens
    if _rebuild_db_identity(store.db_path) != identity:
        raise BlockingIOError('local_store_rebuild_database_changed')
    if mode in {'rewind', 'restart'}:
        return _FtsRebuildSnapshot(columns, (), state, identity, (), (), 0,
            job=job, mode=mode, finished=True, directory=directory, active_coverage=coverage,
            directory_parts=directory_parts)
    if mode in {'map_gc', 'map'}:
        rows, selected, consumed = [], [], 0
        for values in candidates:
            if time.monotonic() >= deadline:
                break
            cost = sum(len(_rebuild_content_bytes(value)) for value in values)
            if consumed + cost > max_bytes:
                if not selected:
                    raise _FtsByteBudget(cost, max_bytes, mode)
                break
            rows.append(values)
            selected.append(values[0])
            consumed += cost
        return _FtsRebuildSnapshot(columns, tuple(rows), state, identity, (), (), 0,
            job=job, mode=mode, selected=tuple(selected),
            advance=selected[-1] if selected else job['verify_cursor'],
            finished=finished and len(rows) == len(candidates), directory=directory, active_coverage=coverage,
            directory_parts=directory_parts)
    if mode == 'verify':
        rows, versions, selected, dirty = [], [], [], []
        consumed = 0
        for values in candidates:
            if time.monotonic() >= deadline:
                break
            cost = sum(len(_rebuild_content_bytes(value)) for value in values)
            if consumed + cost > max_bytes:
                if not selected:
                    raise _FtsByteBudget(cost, max_bytes, 'manifest')
                break
            entry = dict(zip(columns, values))
            path = _fts_managed_path(store, {'id': entry['record_id'], 'content_path': entry['path']})
            version = _rebuild_body_version(path)
            try:
                expected_version = tuple(json.loads(entry['version']))
            except (TypeError, ValueError) as exc:
                raise _FtsRebuildDeferred('invalid fts manifest version') from exc
            if version != expected_version:
                dirty.append(entry['rid'])
            rows.append(values)
            selected.append(entry['rid'])
            versions.append((path, version, entry['digest']))
            consumed += cost
        return _FtsRebuildSnapshot(columns, tuple(rows), state, identity, (), tuple(versions), 0,
            job=job, mode=mode, selected=tuple(selected),
            advance=selected[-1] if selected else job['verify_cursor'],
            finished=finished and len(rows) == len(candidates), directory=directory, dirty=tuple(dirty), active_coverage=coverage,
            directory_parts=directory_parts)
    by_id = {values[0]: values for values in candidates}
    admitted_identifiers: set[int] = set()
    sequence = tokens if mode in {'delta', 'delta_live'} else tuple((values[0], values[0]) for values in candidates)
    selected, processed, contents, versions = [], [], [], []
    content_bytes = consumed = 0
    admitted_tokens = []
    for token_value, identifier in sequence:
        if time.monotonic() >= deadline:
            break
        if identifier in admitted_identifiers:
            admitted_tokens.append((token_value, identifier))
            continue
        values = by_id.get(identifier)
        if values is None:
            admitted_identifiers.add(identifier)
            selected.append(identifier)
            admitted_tokens.append((token_value, identifier))
            continue
        row = SelectedBodyRow(dict(zip(columns, values)), conn)
        path = _fts_managed_path(store, row)
        before = _rebuild_body_version(path)
        row_cost = sum(len(_rebuild_content_bytes(value)) for value in values)
        # replacement解码的每个源字节最多成为三个UTF8字节，先限制原完整读取叶。
        if before[0] == 'present':
            body_bound = 3 * path.stat().st_size
        else:
            # Never spend the whole missing-file read on a preview-sized budget.
            byte_length = None
            if (offline_body_tables_allowed(store.db_path.parent)
                    # absent: _body_table_locations 只在建库那一步设置（schema.py:290）；没走那一步的库就没有正文表位置提示
                    and not empty_body_tables_in(conn, getattr(store, "_body_table_locations", None))):
                with store._passive_connection() as reader:
                    byte_length = stored_byte_length(reader, row)
            body_bound = (len(_rebuild_content_bytes(row['content_preview'])) if byte_length is None
                          else 3 * byte_length)
        if consumed + row_cost + body_bound > max_bytes:
            if not selected:
                raise _FtsByteBudget(row_cost + body_bound, max_bytes, 'body')
            break
        content = store._read_content(row)
        if _rebuild_body_version(path) != before:
            raise BlockingIOError('local_store_rebuild_content_changed')
        raw = _rebuild_content_bytes(content)
        if consumed + row_cost + len(raw) > max_bytes:
            raise _FtsRebuildDeferred('fts rebuild deferred: body grew beyond byte budget')
        admitted_identifiers.add(identifier)
        selected.append(identifier)
        processed.append(values)
        admitted_tokens.append((token_value, identifier))
        contents.append((row['id'], row['title'], content))
        versions.append((path, before, hashlib.sha256(raw).hexdigest()))
        consumed += row_cost + len(raw)
        content_bytes += len(raw)
    if _rebuild_db_identity(store.db_path) != identity:
        raise BlockingIOError('local_store_rebuild_database_changed')
    if mode == 'copy':
        advance = selected[-1] if selected else (job['cursor'] if job else None)
        done = finished and len(admitted_tokens) == len(sequence)
        saved_tokens = ()
    else:
        advance = admitted_tokens[-1][0] if admitted_tokens else job['ack']
        done, saved_tokens = not tokens, tuple(admitted_tokens)
    return _FtsRebuildSnapshot(columns, tuple(sorted(processed, key=lambda values: values[0])),
        state, identity, tuple(contents), tuple(versions), content_bytes,
        job=job, mode=mode, selected=tuple(sorted(selected)), tokens=saved_tokens,
        advance=advance, finished=done, directory=directory, active_coverage=coverage,
        directory_parts=directory_parts, publish_after_delta=publish_after_delta)


# LLM: 保留完整raw行、任务及本批正文代次CAS；最终只作有限目录stat，不在写门读正文。
# 函数用途: 拒绝准备后的库、结构、记录、delta或正文变化。
def _fts_validate(store, conn, snapshot):
    # 先拒绝准备后版本/DDL变化；不能让新版本判定遮住原快照CAS异常。
    if snapshot.job is None or not _typed_rebuild_rows_equal(_read_rebuild_state(conn), snapshot.state):
        raise BlockingIOError('local_store_rebuild_snapshot_changed')
    from .schema import _FTS_ACTIVE_COMPLETE_KEY, _read_local_state
    if (snapshot.active_coverage is not None
            and (_read_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY),) != snapshot.active_coverage):
        raise BlockingIOError('local_store_rebuild_active_coverage_changed')
    job = _fts_job(conn)
    matches = _fts_same_job(job, snapshot.job)
    incremental = snapshot.mode == 'copy' or snapshot.mode == 'delta' and not snapshot.finished
    tracked_slice = (snapshot.mode in {'verify', 'map_gc'}
                     or snapshot.mode == 'map' and not snapshot.finished
                     or snapshot.mode == 'delta_live' and not snapshot.publish_after_delta)
    if job is not None and not matches and (incremental or tracked_slice):
        # 并发业务事务只能推进这两个字段。当前片的真实 SQL 行、正文和已捕获序号仍逐一核对。
        matches = _fts_same_job(job, {**snapshot.job, 'epoch': job['epoch'], 'copied': job['copied']})
        if matches and tracked_slice:
            matches = _fts_witness_current(conn, job, _fts_directory_parts(store))
    if (not matches
            or _rebuild_db_identity(store.db_path) != snapshot.db_identity
            or json.loads(job['identity']) != list(snapshot.db_identity)
            or _fts_pack(snapshot.state) != job['state']):
        raise BlockingIOError('local_store_rebuild_snapshot_changed')
    if snapshot.columns:
        if snapshot.mode in {'map_gc', 'map'}:
            columns, rows = _fts_map_rows(conn, identifiers=snapshot.selected, cleanup=snapshot.mode == 'map_gc')
        else:
            columns, rows = _fts_document_rows(conn, snapshot.selected, manifest=snapshot.mode == 'verify')
        if columns != snapshot.columns or not _typed_rebuild_rows_equal(rows, snapshot.rows):
            raise BlockingIOError('local_store_rebuild_snapshot_changed')
    if snapshot.mode in {'delta', 'delta_live'}:
        tokens = tuple(tuple(row) for row in conn.execute(
            'SELECT seq,rid FROM maintenance_fts_delta WHERE job_id=? AND seq>? AND seq<=? ORDER BY seq',
            (job['job_id'], job['ack'], snapshot.advance)))
        if not _typed_rebuild_rows_equal(tokens, snapshot.tokens):
            raise BlockingIOError('local_store_rebuild_delta_changed')
        if snapshot.finished and conn.execute(
                'SELECT 1 FROM maintenance_fts_delta WHERE job_id=? AND seq>? LIMIT 1',
                (job['job_id'], job['ack'])).fetchone():
            raise BlockingIOError('local_store_rebuild_delta_changed')
    for path, version, _digest in snapshot.versions:
        if _rebuild_body_version(path) != version:
            raise BlockingIOError('local_store_rebuild_content_changed')
    if snapshot.mode in {'verify', 'map_gc', 'map', 'restart', 'rewind', 'delta_live'} or (
            snapshot.mode == 'delta' and snapshot.finished):
        parts = _fts_directory_parts(store)
        if (_fts_directory(store, parts) != snapshot.directory
                and not (tracked_slice and _fts_witness_current(conn, job, parts))):
            raise BlockingIOError('local_store_rebuild_content_directory_changed')


# LLM: 仅适配原_replace_fts_row的两条固定SQL，保留真实故障注入路径，不提供active回退。
# 类用途: 将原写叶绑定到影子及本条records rowid。
class _FtsShadowConnection:
    # LLM: 包装仅存本次事务栈，不泄漏连接或提交来源。
    # 函数用途: 绑定当前影子文档rowid。
    def __init__(self, conn, rid):
        self.conn, self.rid, self.inserted = conn, rid, False

    # LLM: 不作通用SQL替换，固定原叶之外立即拒绝。
    # 函数用途: 精确转发原删除和插入到影子表。
    def execute(self, sql, parameters=()):
        normalized = ' '.join(sql.split())
        if normalized == 'DELETE FROM records_fts WHERE id = ?':
            # id冲突已由有唯一索引的manifest处理；此叶只能删除当前绑定rowid，避免UNINDEXED列全扫。
            return self.conn.execute('DELETE FROM maintenance_fts_shadow WHERE rowid = ?', (self.rid,))
        if normalized == 'INSERT INTO records_fts(id, title, content) VALUES (?, ?, ?)':
            cursor = self.conn.execute('INSERT INTO maintenance_fts_shadow(rowid,id,title,content) VALUES(?,?,?,?)',
                                       (self.rid, *parameters))
            self.inserted = True
            return cursor
        raise ValueError('unsupported SQL in FTS shadow adapter')


# LLM: 映射、正文版本和影子同事务，copied保持真实当前文档计数。
# 函数用途: 通过原真实写叶替换一条影子文档。
def _fts_write_doc(store, conn, values, columns, content, version):
    row = dict(zip(columns, values))
    rid = values[0]
    existing = tuple(item[0] for item in conn.execute(
        'SELECT rid FROM maintenance_fts_docs WHERE rid=? OR record_id=?', (rid, row['id'])))
    for old_rid in existing:
        conn.execute('DELETE FROM maintenance_fts_shadow WHERE rowid=?', (old_rid,))
        conn.execute('DELETE FROM maintenance_fts_docs WHERE rid=?', (old_rid,))
    adapter = _FtsShadowConnection(conn, rid)
    store._replace_fts_row(adapter, row['id'], row['title'], content)
    if not adapter.inserted:
        raise _FtsRebuildDeferred('fts shadow writer did not insert a document')
    path, body_version, digest = version
    conn.execute('INSERT INTO maintenance_fts_docs(rid,record_id,path,version,digest,bytes) VALUES(?,?,?,?,?,?)',
        (rid, row['id'], str(path), json.dumps(body_version), digest, len(_rebuild_content_bytes(content))))
    conn.execute('UPDATE maintenance_fts_job SET copied=copied+? WHERE slot=1', (1 - len(existing),))


# LLM: 缺失和rowid复用以当前raw记录为准，ack与本批影子变化同事务。
# 函数用途: 应用本批正文及删除映射。
def _fts_apply_documents(store, conn, snapshot):
    actual = {values[0] for values in snapshot.rows}
    for rid in snapshot.selected:
        if rid not in actual:
            removed = conn.execute('SELECT 1 FROM maintenance_fts_docs WHERE rid=?', (rid,)).fetchone() is not None
            conn.execute('DELETE FROM maintenance_fts_shadow WHERE rowid=?', (rid,))
            conn.execute('DELETE FROM maintenance_fts_docs WHERE rid=?', (rid,))
            if removed:
                conn.execute('UPDATE maintenance_fts_job SET copied=copied-1 WHERE slot=1')
    content_by_id = {record_id: (content, version) for (record_id, _title, content), version
                     in zip(snapshot.contents, snapshot.versions)}
    for values in snapshot.rows:
        row = dict(zip(snapshot.columns, values))
        content, version = content_by_id[row['id']]
        _fts_write_doc(store, conn, values, snapshot.columns, content, version)


def _fts_delete_delta(conn, where, parameters):
    # 这里只删除内部序号、整数 rowid 与随机 job id。正文、标题和退休索引仍全程 secure_delete=ON。
    conn.execute('PRAGMA secure_delete=FAST')
    try:
        return conn.execute('DELETE FROM maintenance_fts_delta WHERE ' + where, parameters).rowcount
    finally:
        conn.execute('PRAGMA secure_delete=ON')


# LLM: cursor只推进真实提交；verify与map共用epoch/目录fence，旧映射先有界回收。
# 函数用途: 提交基线、delta、验证、映射及发表的状态转换。
def _fts_apply(store, conn, snapshot):
    job = snapshot.job
    if snapshot.mode == 'copy':
        _fts_apply_documents(store, conn, snapshot)
        _fts_update(conn, cursor=job['upper'] if snapshot.finished else snapshot.advance,
                    phase='delta' if snapshot.finished else 'copy')
    elif snapshot.mode in {'delta', 'delta_live'}:
        _fts_apply_documents(store, conn, snapshot)
        if snapshot.tokens:
            _fts_delete_delta(conn, 'seq>? AND seq<=? AND job_id=?', (job['ack'], snapshot.advance, job['job_id']))
        if snapshot.mode == 'delta_live':
            _fts_update(conn, ack=snapshot.advance)
            if snapshot.publish_after_delta and not _fts_delta_window(
                    conn, {**job, 'ack': snapshot.advance}, 1):
                return _fts_publish(store, conn, snapshot)
        elif snapshot.finished or (
            snapshot.tokens
            and not _fts_delta_window(conn, {**job, 'ack': snapshot.advance}, 1)
            and conn.execute('SELECT epoch FROM maintenance_fts_job WHERE slot=1').fetchone()[0] == job['epoch']
            and _fts_directory(store) == snapshot.directory
        ):
            # 本批已清空真实增量；同一事务建立首个校验边界，避免等到下一次读到空队列。
            _fts_seed_witness(conn, job, snapshot.directory_parts)
            _fts_update(conn, ack=snapshot.advance, phase='verify', verify_cursor=None,
                        verified_count=0, verified_epoch=job['epoch'], directory=json.dumps(snapshot.directory))
        else:
            _fts_update(conn, ack=snapshot.advance)
    elif snapshot.mode == 'rewind':
        _fts_update(conn, phase='delta', verify_cursor=None, verified_count=0, verified_epoch=None, directory=None)
    elif snapshot.mode == 'restart':
        _fts_seed_witness(conn, job, snapshot.directory_parts)
        _fts_update(conn, phase='verify', verify_cursor=None, verified_count=0,
                    verified_epoch=job['epoch'], directory=json.dumps(snapshot.directory))
    elif snapshot.mode == 'map_gc':
        for fts_rid in snapshot.selected:
            conn.execute('DELETE FROM maintenance_fts_retired_map WHERE fts_rid=?', (fts_rid,))
        if snapshot.finished and _fts_witness_available(conn):
            top = conn.execute('SELECT rowid FROM records_fts ORDER BY rowid DESC LIMIT 1').fetchone()
            conn.execute('INSERT OR REPLACE INTO maintenance_fts_verify_witness VALUES(?,?)',
                         (_FTS_WITNESS_MAP_UPPER, json.dumps(top[0] if top else None)))
        _fts_update(conn, phase='map' if snapshot.finished else 'map_gc', verify_cursor=None)
    elif snapshot.mode == 'map':
        for fts_rid, record_id in snapshot.rows:
            conn.execute('INSERT OR REPLACE INTO maintenance_fts_retired_map(fts_rid,job_id,epoch,record_id) VALUES(?,?,?,?)',
                         (fts_rid, job['job_id'], job['verified_epoch'], record_id))
        if snapshot.finished:
            return _fts_publish(store, conn, snapshot)
        _fts_update(conn, verify_cursor=snapshot.advance)
    elif snapshot.dirty:
        for rid in snapshot.dirty:
            conn.execute('INSERT INTO maintenance_fts_delta(job_id,rid) SELECT ?,? '
                         'WHERE NOT EXISTS (SELECT 1 FROM maintenance_fts_delta_pending WHERE rid=?)',
                         (job['job_id'], rid, rid))
        _fts_update(conn, phase='delta', verify_cursor=None, verified_count=0, verified_epoch=None, directory=None)
    elif snapshot.finished:
        _fts_update(conn, phase='map_gc', verify_cursor=None,
                    verified_count=job['verified_count'] + len(snapshot.selected))
    else:
        _fts_update(conn, verify_cursor=snapshot.advance,
                    verified_count=job['verified_count'] + len(snapshot.selected))
    return _fts_reply(_fts_job(conn), 'partial', True)


# LLM: 发表仅写最后有限映射批次，无全表INSERT SELECT；换名、事件、完成键及退休防护同提交。
# 函数用途: 在正文和真实旧active映射的共同fence闭合后原子发表。
def _fts_publish(store, conn, snapshot):
    job = _fts_job(conn)
    unchanged = (job['verified_epoch'] == job['epoch']
                 and tuple(json.loads(job['directory'])) == snapshot.directory
                 and job['verified_count'] == job['copied'])
    tracked = (job['verified_epoch'] != job['epoch']
               and _fts_witness_current(conn, job, snapshot.directory_parts))
    if (job['phase'] != 'map' or not (unchanged or tracked)
            or _fts_delta_window(conn, job, 1)):
        raise BlockingIOError('local_store_rebuild_publish_fence_changed')
    if _fts_directory(store) != snapshot.directory:
        raise BlockingIOError('local_store_rebuild_content_directory_changed')
    for name in _fts_capture_sql():
        conn.execute('DROP TRIGGER ' + name)
    conn.execute('ALTER TABLE records_fts RENAME TO maintenance_fts_retired')
    conn.execute('ALTER TABLE maintenance_fts_shadow RENAME TO records_fts')
    for statement in _fts_retired_sql().values():
        conn.execute(statement)
    store._record_event(conn, 'fts_rebuilt', '', {'count': job['copied']})
    store._record_fts_schema_version(conn)
    store._record_fts_rebuild_complete(conn)
    conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?, 'true')", (FTS_ROWID_ALIGNED_KEY,))
    if _fts_witness_available(conn):
        conn.execute('DELETE FROM maintenance_fts_verify_witness')
    verify_cursor = job['verify_cursor'] if snapshot.publish_after_delta else snapshot.advance
    _fts_update(conn, phase='complete', verify_cursor=verify_cursor, verified_count=job['copied'])
    if _fts_directory(store) != snapshot.directory:
        raise BlockingIOError('local_store_rebuild_content_directory_changed')
    return _fts_reply(_fts_job(conn), 'complete', True)


# LLM: 退休副本在发表外按预算删除，映射随文档主键擦除，剩余映射亦分批回收。
# 函数用途: 回收退休索引、manifest、delta和映射，为新重建腾位。
def _fts_cleanup_locked(store, limits):
    max_rows, max_bytes, deadline = limits
    with store._connection() as conn:
        job = _fts_job(conn)
        if job is None:
            return {'removed': 0, 'pending': False}
        if job['phase'] != 'complete':
            raise _FtsRebuildDeferred('fts retirement deferred: rebuild still active')
        retired = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_fts_retired'").fetchone() is not None
        candidates = (tuple(tuple(row) for row in conn.execute(
            'SELECT rowid,COALESCE(length(CAST(title AS BLOB)),0)'
            '+COALESCE(length(CAST(content AS BLOB)),0) FROM maintenance_fts_retired ORDER BY rowid LIMIT ?',
            (max_rows,))) if retired else ())
        retired_ids, consumed = [], 0
        for rid, size in candidates:
            if time.monotonic() >= deadline:
                break
            if consumed + size > max_bytes:
                if not retired_ids:
                    raise _FtsByteBudget(size, max_bytes, 'retired')
                break
            retired_ids.append(rid)
            consumed += size
        remaining = max_rows - len(retired_ids)
        docs = (tuple(row[0] for row in conn.execute(
            'SELECT rid FROM maintenance_fts_docs ORDER BY rid LIMIT ?', (remaining,)))
            if remaining and time.monotonic() < deadline else ())
        remaining -= len(docs)
        deltas = (tuple(row[0] for row in conn.execute(
            'SELECT seq FROM maintenance_fts_delta ORDER BY seq LIMIT ?', (remaining,)))
            if remaining and time.monotonic() < deadline else ())
        remaining -= len(deltas)
        maps = (tuple(row[0] for row in conn.execute(
            'SELECT fts_rid FROM maintenance_fts_retired_map ORDER BY fts_rid LIMIT ?', (remaining,)))
            if remaining and time.monotonic() < deadline else ())
        has_docs = conn.execute('SELECT 1 FROM maintenance_fts_docs LIMIT 1').fetchone() is not None
        has_deltas = conn.execute('SELECT 1 FROM maintenance_fts_delta LIMIT 1').fetchone() is not None
        has_maps = conn.execute('SELECT 1 FROM maintenance_fts_retired_map LIMIT 1').fetchone() is not None
    if not retired and not has_docs and not has_deltas and not has_maps:
        return {'removed': 0, 'pending': False}
    if ((candidates and not retired_ids) or
            (not retired_ids and not docs and not deltas and not maps and time.monotonic() >= deadline)):
        return {'removed': 0, 'pending': True}

    # LLM: 捕获器只能缩小旧副本；重复删除幂等，异常不在事务外补清账。
    # 函数用途: 提交已准备的一批回收，空表DROP不属于发表事务。
    def operation(conn):
        if not _fts_same_job(_fts_job(conn), job):
            raise BlockingIOError('local_store_rebuild_retirement_changed')
        removed = 0
        for rid in retired_ids:
            cursor = conn.execute('DELETE FROM maintenance_fts_retired WHERE rowid=?', (rid,))
            removed += max(0, cursor.rowcount)
            conn.execute('DELETE FROM maintenance_fts_retired_map WHERE fts_rid=?', (rid,))
        for rid in docs:
            cursor = conn.execute('DELETE FROM maintenance_fts_docs WHERE rid=?', (rid,))
            removed += max(0, cursor.rowcount)
        if deltas:
            placeholders = ','.join('?' for _ in deltas)
            removed += max(0, _fts_delete_delta(conn, 'seq IN (' + placeholders + ')', deltas))
        for fts_rid in maps:
            cursor = conn.execute('DELETE FROM maintenance_fts_retired_map WHERE fts_rid=?', (fts_rid,))
            removed += max(0, cursor.rowcount)
        still_retired = False
        if retired:
            still_retired = conn.execute('SELECT 1 FROM maintenance_fts_retired LIMIT 1').fetchone() is not None
            if not still_retired:
                for name in _fts_retired_sql():
                    conn.execute('DROP TRIGGER ' + name)
                # backing segments的DROP耗时不受max_ms硬限制；明确留在发表事务外。
                conn.execute('DROP TABLE maintenance_fts_retired')
        pending = bool(still_retired or conn.execute('SELECT 1 FROM maintenance_fts_docs LIMIT 1').fetchone()
                       or conn.execute('SELECT 1 FROM maintenance_fts_delta LIMIT 1').fetchone()
                       or conn.execute('SELECT 1 FROM maintenance_fts_retired_map LIMIT 1').fetchone())
        return {'removed': removed, 'pending': pending}
    return _fts_transaction(store, operation)
