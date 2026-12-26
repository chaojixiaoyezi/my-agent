"""Gateway 就绪后的可抢占旧库升级。数据库和切换日志是持久权威。"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections import OrderedDict
from pathlib import Path

from ..common.host_path_safety import is_real_directory_within
from ..common.step_looks import one_step, step_real_path
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
from ..settings.defaults import config_value_or_default
from .directory_paging import directory_page
from .storage_lane_proof import StorageLaneProofs, StorageRechecks
from .storage_lanes import StorageLaneBudget

_LOGGER = logging.getLogger(__name__)
# 每轮至多四个普通冷候选。活动、已到期的备份和未完的续作各有独立机会。
_STORAGE_UPGRADE_COLD_COUNT = 4


def _local_upgrade_candidate(owner, db):
    from ..local_storage.candidate_paths import local_store_database_candidate_exists
    from ..local_storage.shadow_rebuild import _journal

    return local_store_database_candidate_exists(owner, db) or (
        is_real_directory_within(owner, db.parent) and os.path.lexists(_journal(db))
    )


# 函数用途: 这个路径上现在是哪一份文件；没有文件时是 None。
def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 这个人还没有运行库，建好以后就是一份没见过的文件
        return None
    return info.st_dev, info.st_ino


def _local_page_budget() -> StorageLaneBudget:
    return StorageLaneBudget(
        STORAGE_LANE_SLICE_ENTRIES, None, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000,
    )


class AutomaticStorageUpgrade:
    def __init__(self, agent, owners_dir: Path, base_home: Path | None, idle_seconds: float):
        self.agent = agent
        self.owners_dir = Path(owners_dir)
        self.base_home = base_home
        self.idle_seconds = idle_seconds
        self._base_pending = base_home is not None
        self._owner_cursor = None
        self._remaining = None
        self._current_owner = None
        # 只保留当前 owner、库和备份页，走到本 owner 的最后一个候选才交给下一 owner。
        self._store_progress = {}
        self._pass_finished = False
        self._proofs = StorageLaneProofs("upgrade")
        self._retry = StorageRechecks(self._proofs.max_owners, self.idle_seconds)
        self._steady = False
        self._candidates = None
        # 确认过有索引的运行库，按文件本身记：索引建好就一直在，换了整份文件（压缩、修复）才要再看。
        self._indexed = OrderedDict()

    def _policy(self, owner):
        from ..local_storage.maintenance import LOCAL_STORE_VACUUM_FREE_PERCENT
        from ..local_storage.shadow_rebuild import SHADOW_REBUILD_BACKUP_RETENTION_DAYS
        from ..runtime_db.current_obligations import RARE_EVENT_INDEX_SQL
        from ..runtime_db.operation_index_contract import TOOL_OPERATION_CREATED_INDEX_SQL
        from ..runtime_db.schema import RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION

        config = self.agent.config
        store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
        return (RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION, TOOL_OPERATION_CREATED_INDEX_SQL, RARE_EVENT_INDEX_SQL,
                SHADOW_REBUILD_BACKUP_RETENTION_DAYS, LOCAL_STORE_VACUUM_FREE_PERCENT,
                getattr(config, "runtime_db_operation_index_budget_ms", 0),
                getattr(config, "local_store_shadow_rebuild_budget_seconds", 0),
                (str(store.db_path), str(store.files_dir)) if store is not None else None)

    def _next_owner(self):
        if self._steady:
            if self._candidates is None:
                self._candidates = self._steady_owners()
            owner = next(self._candidates, None)
            if owner is None:
                self._candidates = None
            return owner
        owner = self._discover()
        if self._pass_finished or (owner is None and self._owner_cursor is None):
            self._steady = True
        return owner

    def _steady_owners(self):
        from .owner_resolver import owner_identity_from_owner_id, resolve_owner_home_location

        selected = {}
        take = getattr(getattr(self.agent, "_active_owner_registry", None), "take_upgrade_activity", None)
        for _ in range(_STORAGE_UPGRADE_COLD_COUNT):
            if take is None or (identity := take()) is None:
                break
            try:
                home = resolve_owner_home_location(self.owners_dir.parent, identity).owner_home_dir
                if owner_identity_from_owner_id(home.relative_to(self.owners_dir).as_posix()) == identity:
                    selected[home] = None
            except (OSError, RuntimeError, ValueError):
                continue
        for _ in range(_STORAGE_UPGRADE_COLD_COUNT):
            owner = self._proofs.take_due()
            if owner is None:
                break
            selected[owner] = None
        for owner in selected:
            self._retry.forget(owner)
        # 仍用原发现器；小批复核来源代次，不再按 owner 总数构建一轮。这几个人的上级文件夹是同一批，只看一次。
        with one_step():
            for _ in range(_STORAGE_UPGRADE_COLD_COUNT):
                owner = self._discover()
                if owner is None:
                    break
                if owner not in self._retry:
                    selected[owner] = None
                if self._pass_finished:
                    self._pass_finished = False
                    break
        # 只续本轮开始前的积压；本轮又延期的条目不得立即进入忙循环。
        now = time.monotonic()
        for owner in selected:
            if not self._proofs.looked_recently(owner, self._policy(owner)):
                yield owner
        while (owner := self._retry.take_due(now)) is not None:
            yield owner

    def _later(self, owner):
        self._retry.later(owner)

    def _discover(self):
        from ..owner_wake_discovery import discover_owner_home_page

        if self._base_pending:
            self._base_pending = False
            return self.base_home
        discovery = getattr(getattr(self.agent, "_owner_wake_hints", None), "discovery", None)
        if self._owner_cursor is None and discovery is not None and discovery.key == str(step_real_path(self.owners_dir)):
            candidate = discovery.upgrade_candidate(self._remaining)
            if candidate is not NotImplemented:
                home, self._remaining = candidate
                if home is None:
                    self._base_pending = self.base_home is not None
                return home
            self._remaining = None
        page = discover_owner_home_page(self.owners_dir, limit=1, after_cursor=self._owner_cursor)
        self._owner_cursor = page.next_cursor
        if not page.targets:
            self._base_pending = page.next_cursor is None and self.base_home is not None
            return None
        if page.next_cursor is None:
            self._base_pending = self.base_home is not None
            # 下一拍先交还低峰间隔；本项仍要处理。
            self._pass_finished = True
        return Path(page.targets[0].home_dir)

    def run(self, stop_event):
        from .storage_migration import idle_foreground_window

        while not stop_event.is_set():
            if self._pass_finished and self._current_owner is None:
                self._pass_finished = False
                if stop_event.wait(self.idle_seconds):
                    return
            foreground_window = idle_foreground_window()
            if foreground_window is None:
                stop_event.wait(self.idle_seconds)
                continue

            def is_idle():
                return not stop_event.is_set() and foreground_window()

            try:
                if self._current_owner is None:
                    self._current_owner = self._next_owner()
                    if self._current_owner is None:
                        stop_event.wait(self.idle_seconds)
                        continue
                    owner = self._current_owner
                    if owner != self.base_home and not is_real_directory_within(self.owners_dir.parent, owner):
                        self._current_owner = None
                        if stop_event.wait(min(self.idle_seconds, STORAGE_LANE_SLICE_MS / 1000)):
                            return
                        continue
                    policy = self._policy(owner)
                    proof = None if self._proofs.looked_recently(owner, policy) else self._proofs.begin(owner, policy)
                    if proof is None:
                        self._retry.forget(owner)
                        self._current_owner = None
                        if not self._steady and stop_event.wait(min(self.idle_seconds, STORAGE_LANE_SLICE_MS / 1000)):
                            return
                        continue
                    from ..local_storage.fts_upgrade import _WORKSPACES
                    from ..runtime_db.schema import runtime_db_path
                    from .storage_migration import RETENTION_POLICY_PARTS

                    proof.database(runtime_db_path(owner))
                    proof.watch(owner.joinpath(*RETENTION_POLICY_PARTS))
                    proof.watch(owner.joinpath(*_WORKSPACES))
                    self._store_progress["proof"] = proof
                if self._advance_owner(self._current_owner, is_idle):
                    owner = self._current_owner
                    proof = self._store_progress["proof"]
                    # 无库的纯空身份不为提示新建目录，否则会破坏共享发现器的无库事实。
                    durable = self._store_progress.get("has_store") or proof.sources.get("runtime.db") is not None
                    if not self._proofs.finish(proof, self._policy(owner), durable=durable):
                        self._later(owner)
                    else:
                        self._retry.forget(owner)
                    self._current_owner = None
                    self._store_progress.clear()
                    if not self._pass_finished and stop_event.wait(min(self.idle_seconds, STORAGE_LANE_SLICE_MS / 1000)):
                        return
            except Exception as error:
                _LOGGER.warning("STORAGE_AUTO_UPGRADE_DEFERRED error_type=%s", type(error).__name__)
                if "proof" in self._store_progress:
                    self._store_progress["proof"].valid = False
                if "selected" in self._store_progress:
                    self._finish_store()
                else:
                    if self._current_owner is not None:
                        self._later(self._current_owner)
                    self._current_owner = None
                    self._store_progress.clear()
                stop_event.wait(self.idle_seconds)

    def _advance_owner(self, owner, is_idle) -> bool:
        from ..local_storage.cold_segment_engine import IdleStorageScan
        from ..local_storage.maintenance import LOCAL_STORE_VACUUM_FREE_PERCENT
        from ..local_storage.shadow_rebuild import (
            SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS,
            _journal,
            automatic_shadow_rebuild_step,
            recover_interrupted_shadow_rebuild,
        )
        from ..runtime_db.operation_index_maintenance import advance_owner_operation_created_index
        from ..runtime_db.schema import runtime_db_path

        config = self.agent.config
        progress = self._store_progress
        proof = progress.get("proof")
        if not is_idle():
            return False
        if not progress.get("runtime_index_checked"):
            budget = getattr(config, "runtime_db_operation_index_budget_ms", 0)
            identity = _file_identity(runtime_db_path(owner))
            if budget > 0 and identity not in self._indexed:
                # 直调和巡检共享输入版本；有无外层票据不改变内层判定。
                scan = IdleStorageScan(runtime_db_path(owner), ("runtime_index", self._policy(owner)))
                if not scan.unchanged(time.time()):
                    result = advance_owner_operation_created_index(owner, config, is_idle=is_idle)
                    self._report(owner, "runtime_index", result)
                    # 只复用这次确证“没有主库”的普通巡检；下一拍仍看原路径，创建后立即走原安装核验。
                    absent = (result.get("reason") == "runtime_database_missing" and scan.valid
                              and scan.stamps[scan.key[0]] is None)
                    if result.get("status") in {"already_present", "installed"}:
                        self._indexed[identity] = None
                        if len(self._indexed) > self._proofs.max_owners:
                            self._indexed.popitem(last=False)
                    elif absent:
                        scan.remember()
                    elif proof and result.get("status") != "missing":
                        proof.valid = False
            progress["runtime_index_checked"] = True
        if not is_idle():
            return False
        if "selected" not in progress:
            selected = self._next_store(owner, is_idle)
            if selected is None:
                return bool(progress.get("store_scan_finished"))
            progress["selected"] = selected
            progress["has_store"] = True
            if proof:
                proof.database(selected[0])
                proof.watch(_journal(selected[0]))
        if not is_idle():
            return False
        db, files = progress["selected"]
        if not is_real_directory_within(owner, db.parent):
            if proof:
                proof.valid = False
            self._report(owner, "local_shadow", {"status": "deferred", "reason": "local_store_path_unverified"})
            return self._finish_store()

        if "backup_cursor" not in progress:
            fence = SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS
            if os.path.lexists(_journal(db)):
                if proof:
                    proof.valid = False  # 恢复完成也要以新代次重新检查。
                recovery = recover_interrupted_shadow_rebuild(db, deadline=time.monotonic() + fence)
                self._report(owner, "local_recovery", recovery)
                if recovery.get("outcome") == "recovery_pending":
                    return self._finish_store()
            budget = getattr(config, "local_store_shadow_rebuild_budget_seconds", 0)
            # 只跳过未变化的库判定；切换恢复与有时间条件的备份到期照常检查。
            scan = IdleStorageScan(db, ("local_shadow", files, self._policy(owner)))
            if budget > 0 and not scan.unchanged(time.time()):
                if not is_idle():
                    return False
                result = automatic_shadow_rebuild_step(
                    db, files_dir=files, owner_root=owner, min_free_page_ratio=LOCAL_STORE_VACUUM_FREE_PERCENT / 100,
                    deadline=time.monotonic() + budget, fence_window_seconds=fence, is_idle=is_idle,
                    shadow_backoff_initial_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_backoff_initial_seconds",
                    ),
                    shadow_backoff_max_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_backoff_max_seconds",
                    ),
                    shadow_owner_quiet_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_owner_quiet_seconds",
                    ),
                )
                self._report(owner, "local_shadow", result)
                if result.get("reason") in {
                    "shadow_background_below_size", "shadow_background_not_legacy",
                    "shadow_background_below_free_page_ratio",
                }:
                    scan.remember()
                elif proof:
                    proof.valid = False
            progress["backup_cursor"] = {}

        if not is_idle():
            return False
        cursor = self._advance_backup_expiration(owner, db, progress["backup_cursor"], is_idle)
        if cursor is not None:
            progress["backup_cursor"] = cursor
            return False
        return self._finish_store()

    def _finish_store(self) -> bool:
        progress = self._store_progress
        progress.pop("selected")
        progress.pop("backup_cursor", None)
        progress.pop("backup_basis", None)
        progress.pop("backup_changed", None)
        progress.pop("backup_verifying", None)
        return bool(progress.get("store_scan_finished"))

    def _advance_backup_expiration(self, owner, db, cursor, is_idle):
        from ..local_storage.maintenance import local_events_deletion_veto
        from ..local_storage.shadow_rebuild import (
            _backup_retention_path,
            prune_expired_shadow_backups,
        )
        from ..memory_store.retention_scan import _load_policy
        from .storage_migration import RETENTION_POLICY_PARTS

        policy_path = owner.joinpath(*RETENTION_POLICY_PARTS)

        progress = self._store_progress
        proof = progress.get("proof")
        # 函数用途: 现读保留策略。每片开头问一次，真要删某一份之前再问一次；逐项检查只负责及时让出前台。
        def may_delete():
            return local_events_deletion_veto(*_load_policy(policy_path)) is None

        if not is_idle() or not may_delete():
            if proof:
                proof.valid = False
            return None
        try:
            result = prune_expired_shadow_backups(
                db, cursor=cursor, is_idle=is_idle, directory_page=directory_page,
                budget=_local_page_budget(), may_delete=may_delete,
            )
        except BlockingIOError:
            if proof:
                proof.valid = False
            return None
        if result["removed"]:
            self._report(owner, "local_backup_expiration", {"status": "removed", **result})
            progress["backup_changed"] = True
        if proof and proof.valid:
            stamp = result.get("directory_stamp")
            if stamp is None or result.get("reason") or result.get("deferred"):
                proof.valid = False
            basis = progress.setdefault("backup_basis", stamp)
            proof.expires(result.get("next_expiry"))
            for name, observed in result.get("retained", {}).items():
                backup = db.with_name(name)
                proof.watch(backup)
                proof.watch(_backup_retention_path(backup))
                if observed != proof.sources.get(backup.relative_to(owner).as_posix()):
                    proof.valid = False
            if result["complete"] and proof.valid:
                # 删除可能移动目录偏移。先按原游标走完，至多再用一轮复核，不能每删一页都从头重扫。
                if progress.pop("backup_changed", False) and not progress.get("backup_verifying"):
                    progress.pop("backup_basis", None)
                    progress["backup_verifying"] = True
                    return {}
                proof.watch(db.parent)
                if basis != proof.sources.get(db.parent.relative_to(owner).as_posix()):
                    proof.valid = False
        return result["cursor"] if not result["complete"] else None

    def _next_store(self, owner, is_idle):
        from ..local_storage.fts_upgrade import next_owner_local_store_database

        progress = self._store_progress
        if progress.get("store_scan_finished"):
            return None
        if not progress.get("base_store_checked"):
            progress["base_store_checked"] = True
            store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
            if store is not None:
                db, files = Path(store.db_path), Path(store.files_dir)
                if db.is_relative_to(owner) and files.is_relative_to(owner):
                    return db, files
                if proof := progress.get("proof"):
                    proof.valid = False
                self._report(owner, "local_shadow", {"status": "deferred", "reason": "configured_store_outside_owner"})
        budget = _local_page_budget()
        discovered = progress.setdefault("discovery", {})

        def inspect(root, db):
            from ..local_storage.shadow_rebuild import _journal

            if proof := progress.get("proof"):
                proof.watch(db)
                proof.watch(_journal(db))
            candidate = _local_upgrade_candidate(root, db)
            if proof and not candidate and proof.sources.get(db.relative_to(owner).as_posix()) is not None:
                proof.valid = False
            return candidate

        for scanned in range(STORAGE_LANE_SLICE_ENTRIES):
            if not is_idle() or budget.exhausted(scanned):
                return None
            db, complete = next_owner_local_store_database(
                owner, discovered, directory_page=directory_page, inspect_candidate=inspect,
            )
            if complete:
                progress["store_scan_finished"] = True
            if db is not None:
                base_store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
                if base_store is None or db != Path(base_store.db_path):
                    return db, db.parent / "files"
            if complete:
                return None
        return None

    @staticmethod
    def _report(owner, operation, result):
        status = result.get("status", result.get("outcome", "unknown"))
        reason = result.get("reason")
        if status in {"already_present", "disabled", "missing", "no_pending_rebuild"} or reason in {
            "shadow_background_below_size", "shadow_background_below_free_page_ratio", "shadow_background_not_legacy",
            "shadow_background_backoff", "shadow_owner_recently_active",
        }:
            return
        owner_ref = hashlib.sha256(os.fsencode(owner)).hexdigest()[:16]
        _LOGGER.info("STORAGE_AUTO_UPGRADE owner_ref=%s operation=%s status=%s reason=%s before_bytes=%s after_bytes=%s "
                     "fence_elapsed_seconds=%s", owner_ref, operation, status, reason, result.get("before_bytes"),
                     result.get("after_bytes"), result.get("fence_elapsed_seconds"))
