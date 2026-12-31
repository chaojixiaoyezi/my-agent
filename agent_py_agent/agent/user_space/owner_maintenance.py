# LLM: owner 维护的唯一入口与状态文件 O/data/maintenance.json（schema owner-maintenance.v1，只加键、不改旧键含义）。
#   status/last_success_at 是旧汇总口径（有任何错误就 policy_unavailable）；「到底执行了没有」看 apply_outcome，
#   被隔离的路径级错误看 isolated_error_count，最近一次真正执行看 last_applied_at。改动联测 test_owner_maintenance
#   与 test_gateway_owner_maintenance。
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import sqlite3
import stat
import time
from bisect import bisect_left, bisect_right
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.host_path_safety import (
    is_real_directory_within,
    is_real_directory_within_or_raise,
)
from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    list_names_beneath,
    open_directory_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..common.owner_write_errors import BackgroundCommitRefused, ToolWriteContextUnavailable
from ..contracts.optimization_contracts import require_schema_generation
from ..conversation.retired_business import (
    SESSION_SPACE_KEY,
    legacy_business_assignment,
    legacy_business_thread,
)
from ..conversation.store_layout import ConversationStorage
from ..conversation.store_threads import ThreadStore
from ..memory_store.candidate_index_repair import (
    register_waker as register_candidate_repair_waker,  # noqa: F401
)
from ..memory_store.retention import _POLICY_LEVEL_ERROR_CODES, _call_retention_callback
from ..memory_store.retention_scan import _PIN_MAINTENANCE_STOP
from ..workflows.models import redact_bearer_values
from . import CoreStateIO
from .directory_paging import directory_page
from .home_layout import MyAgentHomePaths
from .home_retention import (
    OwnerRetentionPlan,
    apply_owner_retention,
    maintenance_fence,
    require_maintenance_fence,
)
from .storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    owner_conversation_roots,
    owner_retention_override,
)

if TYPE_CHECKING:
    from ..scheduler.history_index import SchedulerHistoryCheckpoint
    from .storage_lanes import StorageLaneRequest

_logger = logging.getLogger(__name__)
pin_maintenance_scope = _PIN_MAINTENANCE_STOP.set  # 只由维护控制器授予连续片，账号准入锁内撤回。

# 维护任务默认每天跑一次：过期内容清理按天为粒度足够，又不会频繁打扰 owner 目录。
_DEFAULT_INTERVAL_SECONDS = 86_400
# 配额账干净且上一轮已走完时，每拍配额对账默认最多处理的目录项数。
_QUOTA_STEADY_MAX_ENTRIES = 256
# 配额账干净且上一轮已走完时，每拍配额对账默认的扫描时间额度（毫秒）。
_QUOTA_STEADY_MAX_MS = 10
# 配额账缺失、脏或一轮未走完时的追赶额度：每拍至少处理这么多目录项，大owner在游标存活期内走完一轮。
_QUOTA_CATCH_UP_MAX_ENTRIES = 1024
# 配额追赶期每拍的扫描时间额度下限（毫秒）。
_QUOTA_CATCH_UP_MAX_MS = 100
# 未传留存时间配置时，每个已接线通道为本拍维护追加的毫秒数。
_OWNER_LANE_SLICE_MS = STORAGE_LANE_SLICE_MS
# 配额高水位时维护提前到期的最短间隔秒数。
_OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS = 300
# 一轮存储通道（每条通道各跑到完成一次）最长持续的秒数，取默认维护周期；超过就开新一轮，游标原样保留。
_STORAGE_LANE_PASS_MAX_SECONDS = _DEFAULT_INTERVAL_SECONDS
# 一次整份拒绝写入摘要日志的原因条数上限；只截断日志，不影响维护状态里的完整 load_errors。
_REFUSAL_REASONS_MAX_COUNT = 8


# 函数用途: 看运行库回收孤儿的三处入口是否还有候选，不读已结执行和旧事件。
def runtime_cleanup_candidates_sql() -> str:
    from ..runtime_db.current_obligations import open_attempt

    return ("SELECT EXISTS(SELECT 1 FROM agent_attempts INDEXED BY idx_agent_attempts_open_time WHERE "
            + open_attempt() + ") OR EXISTS(SELECT 1 FROM agent_runs INDEXED BY idx_agent_runs_created_time "
            "WHERE status='created') OR EXISTS(SELECT 1 FROM resource_locks)")


# 函数用途: 持久索引全空才省去这次写租约。活执行和未到期锁不能凭文件未变而跳过死亡、到期核验。
def runtime_cleanup_idle(repo) -> bool:
    from ..common.settled_files import settled_answer
    from ..runtime_db.repository import RuntimeRepository

    if type(repo) is not RuntimeRepository or repo._open_thread_transaction() is not None:
        return False
    database = os.fspath(repo.db_path)

    # 函数用途: 一份只读快照同时检查三处，重启或跨进程写入后直接问持久索引。
    def idle():
        reader = RuntimeRepository(database, read_only=True, existing_only=True)
        with reader._runtime_connection() as conn:
            return not conn.execute(runtime_cleanup_candidates_sql()).fetchone()[0]

    try:
        return settled_answer(
            f"runtime-cleanup:{int(time.time() // _DEFAULT_INTERVAL_SECONDS)}:{database}",
            (database, database + "-wal", database + ".recovery-intent.json"), idle)
    # keep: 旧库、恢复中或只读核验失败，由原可写入口检查和修复。
    except (OSError, sqlite3.Error, ValueError) as exc:
        _logger.debug("运行清理只读预检未通过 path=%s error=%s，交原回收流程", database, exc)
        return False


# LLM: 只登记本owner使用<数据扩展名>.lock协议的私有目录；不递归、不包含local_users/operations或逻辑锁目录。
# 函数用途: 列出owner维护可回收伴生锁的固定目录，不创建目录。
def owner_lock_sidecar_dirs(home: MyAgentHomePaths) -> tuple[Path, ...]:
    root = home.owner_home_dir
    data_dir = getattr(home, "owner_data_dir", None) or (root / "data")
    return (
        getattr(home, "owner_memory_dir", None) or (root / "memory"),
        getattr(home, "owner_memory_daily_dir", None) or (root / "memory" / "daily"),
        getattr(home, "owner_memory_curator_runs_dir", None) or (root / "memory" / "curator" / "runs"),
        getattr(home, "owner_compact_dir", None) or (root / "compact"),
        getattr(home, "owner_cache_dir", None) or (root / "cache"),
        getattr(home, "owner_tmp_dir", None) or (root / "tmp"),
        getattr(home, "owner_scheduler_dir", None) or (root / "scheduler"),
        *(
            data_dir / name
            for name in ("decision", "context", "skill_learning", "skill_proposals")
            if name != "context" or _context_uses_file_lock(data_dir / "context")
        ),
        (getattr(home, "owner_compact_dir", None) or (root / "compact")) / "conversations",
    )


def _context_uses_file_lock(context_dir: Path) -> bool:
    from . import kept_files

    return kept_files.active_dir(context_dir) is None


# LLM: 从可信owner根逐段nofollow固定已登记目录FD；通用清扫器全程dirfd并排除逻辑锁，原transition逐文件核权。
# 函数用途: 回收owner陈旧孤儿伴生锁，防目录祖先替换越界，保留活锁、数据锁及逻辑锁。
def reclaim_owner_orphan_lock_files(home: MyAgentHomePaths) -> int:
    from ..gateway_parts.io import cleanup_orphan_lock_files

    removed = 0
    for directory in owner_lock_sidecar_dirs(home):
        try:
            relative = directory.relative_to(home.owner_home_dir)
            descriptor = open_directory_beneath(home.owner_home_dir, relative.parts, require_dir_fd=True)
            try:
                removed += cleanup_orphan_lock_files(directory, data_sidecars_only=True,
                    directory_fd=descriptor)
            finally:
                os.close(descriptor)
        except (OSError, NoFollowPathError):
            continue
    return removed


# 函数用途: 到期才轻量触发CLI维护，子代理、受限环境或缺少准入时安静跳过。
def maybe_run_cli_owner_maintenance(agent: object, *, now: float | None = None) -> OwnerMaintenanceResult | None:
    from ..assets.asset_candidates import refresh_owner_asset_candidates
    from ..assets.description_backfill_pass import run_owner_description_backfill
    from ..runtime_context import current_subagent_run_id
    from .managed_owner_generation import require_agent_managed_owner_generation

    home = getattr(agent, "home_paths", None)
    if not isinstance(home, MyAgentHomePaths) or current_subagent_run_id(agent):
        return None
    try:
        require_agent_managed_owner_generation(agent, "request_admission")
    except Exception:
        return None
    with owner_maintenance_target(home.owner_home_dir) as current_owner:
        if not current_owner:
            return None
        _advance_cli_global_index_compaction(home, now=now, config=getattr(agent, "config", None))
        _advance_cli_storage_migration(home, now=now, config=getattr(agent, "config", None))
        refresh_owner_asset_usage(agent, home, now=now)
        refresh_owner_asset_candidates(agent, home, now=now)
        run_owner_description_backfill(agent, home, now=now)
    if not owner_maintenance_due(home.owner_home_dir, now=now):
        return None
    return run_owner_retention_if_due(home, now=now,
        config=getattr(agent, "config", None))


# LLM: 使用账高频刷新（Gateway owner 维护拍的调度历史片与独立 CLI 维护入口共用）：间隔取 capability 配置
#   asset_usage_refresh_seconds（默认 900 秒，0 = 只靠每日留存维护），配置读不到按默认；到期戳与认领都在 usage_store 里
#   （本 owner 使用账自己的状态表），不碰 maintenance.json、不进任何调度锁；任何故障只返回结构化结果，不抛异常。
# 函数用途: 按配置间隔为一个 owner 刷新定时轮次使用统计。
def refresh_owner_asset_usage(agent: object, home: MyAgentHomePaths, *, now: float | None = None) -> dict:
    from ..assets.usage_store import refresh_owner_usage_if_due
    from ..capability.runtime_config_reload import CapabilityConfig, capability_config_for_agent

    interval = CapabilityConfig().asset_usage_refresh_seconds
    if agent is not None:
        try:
            interval = getattr(capability_config_for_agent(agent), "asset_usage_refresh_seconds", interval)
        except Exception:  # noqa: BLE001 - 配置读不到时沿默认间隔，不影响所在维护入口。
            _logger.debug("ASSET_USAGE_REFRESH_CONFIG_UNAVAILABLE", exc_info=True)
    return refresh_owner_usage_if_due(home, interval_seconds=interval, now=now)


def memory_backup_due(home, cursor, now):
    from ..memory_store.migration_backup_pack import due

    return due(home, cursor, now)


def run_memory_backup_page(home, cursor, now, budget):
    """Shared backup root: one bounded gateway election for all source-owner lanes."""
    from ..memory_store.migration import open_migration_backup_database
    from ..memory_store.migration_backup_pack import advance
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
    from .owner_resolver import canonical_owner_home_ref

    return advance(home, cursor, now, budget, canonical_owner_home_ref,
                   open_archive=open_migration_backup_database, capacity_deferred=RuntimeDatabaseDeferred)


# LLM: 共享 global_index 的物理压缩是宿主级唯一通道：没有 Gateway 的 CLI 也要能把它推完，所以每次到点都在任何 owner 的
#   maintenance.json 锁之外推进一页，与 Gateway 共用同一份游标和同一把非阻塞选举锁（拿不到即跳过，不重复做），不受本 owner
#   retention.json 到期约束。普通失败只隔离，不改变 owner 维护的到期判断与返回值；两类执行合同错误照原规矩上抛。
# 函数用途: CLI 维护入口推进一页宿主级共享索引压缩。
def _advance_cli_global_index_compaction(home: MyAgentHomePaths, *, now: float | None, config: object) -> None:
    from .home_index_compact import run_global_index_compaction_slice

    try:
        run_global_index_compaction_slice(home, now=now, config=config)
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception:
        return


# LLM: 运行库保留期在迁移开启（份额>0）而本 owner 还没有清单时一行也不瘦身、不删除，只等迁移推进者；没有 Gateway 的宿主
#   没有迁移线程，所以 CLI 维护入口每次都在 owner 的 maintenance.json 锁之外为本 owner 推进迁移，预算与 Gateway 同源，
#   排在运行库保留通道之前。安静或零行的片只把轮转游标留在本进程里；每条命令一个进程时下一条命令又从清单游标那一域开始，
#   所以本入口在没有封存进展时接着推进下一域，至多一轮（追平且未到期的域不调用域入口，代价只是几次 stat），有进展即停。
#   与 Gateway 线程共用 owner 级非阻塞推进锁（拿不到即停，不重复推进）；份额为 0 时不推进，保留期沿原 TTL。
#   普通失败只隔离，不改变 owner 维护的到期判断与返回值；两类执行合同错误照原规矩上抛。
# 函数用途: CLI 维护入口为本 owner 推进存储迁移，至多一轮、有封存进展即停。
def _advance_cli_storage_migration(home: MyAgentHomePaths, *, now: float | None, config: object) -> None:
    from . import storage_migration

    budget = storage_migration.storage_migration_slice_budget(config)
    if budget is None:
        return
    try:
        for _ in storage_migration.DOMAIN_ORDER:
            receipt = storage_migration.run_storage_migration_slice(
                Path(home.owner_home_dir), **budget, now=now)
            if receipt.get("reason") == "busy" or receipt.get("rows") or receipt.get("segments"):
                return
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception:
        return


# LLM: status 保持旧口径；apply_outcome（applied / refused / legal_hold）、isolated_error_count 与 failed_action_count
#   供 Gateway 摘要区分「整次被拒」「执行期动作失败」和「执行了、只是隔离了 N 条」。没跑（not_due）时新字段为空值，
#   to_dict 也不输出它们。epoch/carried/reasons/target 只供摘要按 epoch 计数和记录拒绝原因，不写盘、不进 to_dict：
#   carried=True 表示 apply_outcome 与 reasons 沿用上一 epoch（续扫片），不是本轮新判定。
# 类用途: 一次维护调用的结果：跑没跑、旧状态、执行结果、被隔离的错误条数与执行期失败的动作数。
@dataclass(frozen=True)
class OwnerMaintenanceResult:
    ran: bool
    status: str
    retention: OwnerRetentionPlan | None = None
    apply_outcome: str = ""
    isolated_error_count: int = 0
    failed_action_count: int = 0
    epoch: int = 0
    carried: bool = False
    reasons: tuple[str, ...] = ()
    target: str = ""
    # 仅本次返回给网关的一位提示，不写 maintenance、游标或对外回执。
    projection_opened: bool = field(default=False, repr=False, compare=False)
    # None: not visited; empty: visited but no positive continuation; otherwise one owner-relative store.
    projection_store: str | None = field(default=None, repr=False, compare=False)

    # LLM: 旧键原样输出；新键只在真正跑过时附加，not_due 的输出与旧版逐字相同。
    # 函数用途: 转成可打印或测试比对的字典。
    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ran": self.ran, "status": self.status}
        if self.apply_outcome:
            payload["apply_outcome"] = self.apply_outcome
            payload["isolated_error_count"] = self.isolated_error_count
            payload["failed_action_count"] = self.failed_action_count
        if self.retention is not None:
            payload["retention"] = self.retention.to_dict()
        return payload


# LLM: 仅惰性调用原只读压力接口；缺失不推断压力，普通读取故障不改变策略。
# 函数用途: 只读探测原配额账压力，接口未合入或读取不可用时不改变维护节拍。
def _owner_pressure_for_root(root: Path) -> dict | None:
    try:
        module = importlib.import_module('agent_py_agent.agent.user_space.owner_quota')
        probe = getattr(module, 'owner_quota_pressure', None)
        return probe(root) if callable(probe) else None
    except (OSError, ValueError):
        return None


# 函数用途: 将当前所有者根交给原只读压力探测，不扫描目录或改变保留期。
def _owner_pressure(home) -> dict | None:
    return _owner_pressure_for_root(home.owner_home_dir)


# 正式LocalStore默认启用FTS；结构维护沿同一owner根和写门，不复活已退役的上层性能开关。
def _advance_local_fts_projection(home, previous, current):
    from ..local_storage.fts_upgrade import advance_upgrade
    from .directory_paging import directory_page

    return advance_upgrade(home.owner_home_dir, previous, current, directory_page=directory_page)


def _event_idle_check():
    from .storage_migration import idle_foreground_window

    # 同一页的所有库和每个短事务都使用入场时的窗口，短请求结束后也不重开窗口。
    window = idle_foreground_window()
    return lambda: window is not None and window()


def maintain_owner_local_events_lane(request: StorageLaneRequest) -> dict:
    """将 owner 目录勘查能力接入原 LocalStore 事件维护入口。"""
    from ..local_storage.maintenance import maintain_local_events_lane
    from .storage_lanes import _real_directory, lane_directory_entry

    return maintain_local_events_lane(request, idle=_event_idle_check(), workspace_exists=_real_directory,
                                      directory_entry=lane_directory_entry)


def _maintenance_marker(path, *, context):
    current = CoreStateIO.maintenance.route(path)
    if current.require_route():
        return current.snapshot().payload(current.domain)
    return read_json_object_report(path, context=context).payload


def _publish_marker(path, payload, expected):
    current = CoreStateIO.maintenance.route(path)
    if current.require_route():
        from .home_retention import require_maintenance_fence

        current.publish(payload, validate=lambda doc: require_maintenance_fence(doc, expected))
    else:
        write_json_file_atomic_unlocked(path, payload)


def _read_fts_maintenance_state(path):
    current = CoreStateIO.maintenance.route(path)
    if current.require_route():
        return current.snapshot().payload(current.domain)
    return _legacy_maintenance_state(path)


# 函数用途: 已在旧名锁里核过路由时直接取旧件，损坏仍按原合同报错。
def _legacy_maintenance_state(path):
    report = read_json_object_report(path, context='owner_maintenance.fts_source')
    if report.load_error is not None:
        error = ValueError('FTS_MAINTENANCE_SOURCE_UNREADABLE')
        error.load_error = report.load_error
        raise error
    return report.payload


def _write_local_fts_projection(path, previous, projection):
    """只保存原发现游标；重建事实由同一SQLite job持有，不签删除许可。"""
    if projection is None:
        return OwnerMaintenanceResult(False, 'not_due')
    saved = previous.get('local_store_fts_upgrade')
    if (isinstance(saved, dict) and saved.get('cursor') == projection['cursor']
            and saved.get('next_at') == projection['next_at'] and not _storage_fence_lagging(previous)):
        # 续点与到期时刻都没变：不重写状态、不推进轮次，也不刷新配额行；落后的storage快照仍走下面的写入丢弃。
        return OwnerMaintenanceResult(False, 'not_due')
    from .home_retention import require_maintenance_fence
    from .owner_quota import refresh_owner_quota_host_rows

    expected = maintenance_fence(previous)
    require_maintenance_fence(_read_fts_maintenance_state(path), expected)
    payload = {**previous, 'schema_generation': 1, 'schema_version': 'owner-maintenance.v1',
               'maintenance_epoch': expected[1] + 1, 'local_store_fts_upgrade': projection}
    # 同轮的storage快照随top-level一起前进，否则下一次配额续片会以两者不同轮拒绝；落后的快照不补齐轮次，整份丢弃。
    storage = previous.get('storage_maintenance')
    if isinstance(storage, dict) and maintenance_fence(storage) == expected:
        payload['storage_maintenance'] = {**storage, 'schema_generation': 1, 'maintenance_epoch': expected[1] + 1}
    elif _storage_fence_lagging(previous):
        del payload['storage_maintenance']
    _publish_marker(path, payload, expected)
    refresh_owner_quota_host_rows(path.parent.parent, ('data', ''))
    return OwnerMaintenanceResult(True, 'index_maintenance')


# LLM: storage_maintenance是同一maintenance.json里的续作快照，须与top-level同代际、同轮次发表。同代际但轮次落后的快照
#   （旧版FTS投影写者只推进top-level轮次）无法证明其游标仍属当前轮次：不补齐轮次后续用，由调用方整份丢弃并改走完整维护。
#   轮次更大或代际不同的快照不在此列，配额续片门照旧以MAINTENANCE_FENCE_CONFLICT拒绝。
# 函数用途: 判断维护状态里的storage_maintenance快照是否落后于top-level维护轮次。
def _storage_fence_lagging(marker: dict) -> bool:
    storage = marker.get('storage_maintenance')
    if not isinstance(storage, dict):
        return False
    generation, epoch = maintenance_fence(marker)
    storage_generation, storage_epoch = maintenance_fence(storage)
    return storage_generation == generation and storage_epoch < epoch


# 只复用最近已核实的历史索引完整性；冻结窗口不随命中顺延。
_HISTORY_COVERAGE_RECHECK_SECONDS = 300.0


# LLM: 仅作单进程维护提示，不授权调度、删除或派发；身份或四件套变化时重新读原历史与投影。
# 函数用途: 在完整性检查两侧取同一代指纹。异常只撤销复用机会，不取代原检查的报错与续点。
def _history_coverage_key(index, home):
    try:
        stamp = index.maintenance_stamp()
    except (OSError, ValueError):
        return None
    if stamp is None:
        return None
    return (home.owner_provider, home.owner_kind, home.owner_id, index.source, stamp)


@dataclass(frozen=True)
class SchedulerHistoryMaintenance:
    checkpoint: SchedulerHistoryCheckpoint
    progressed: bool
    logged_at: float | None
    error: str = ""
    coverage_key: tuple | None = field(default=None, repr=False, compare=False)
    verified_at: float = field(default=0.0, repr=False, compare=False)

    @property
    def status(self) -> dict[str, bool | int]:
        return self.checkpoint.status

    @property
    def history_pending(self) -> bool:
        return not self.checkpoint.complete


def advance_scheduler_history_slice(
    home: MyAgentHomePaths, *, previous: SchedulerHistoryMaintenance | None = None,
    log_interval_seconds: float, now: float | None = None,
) -> SchedulerHistoryMaintenance:
    """独立于留存开关和调度相位追赶大欠账，续点只保存在历史投影库。"""
    from ..scheduler.history_index import SchedulerHistoryCheckpoint, SchedulerHistoryIndex
    from ..scheduler.repository import _SchedulerRecordParsing
    from .managed_owner_generation import require_managed_owner_generation

    managed = require_managed_owner_generation("request_admission")
    parser = _SchedulerRecordParsing()
    parser.owner = {"provider": home.owner_provider or "local", "kind": home.owner_kind or "main",
                    "id": home.owner_id or "local/main"}
    index = SchedulerHistoryIndex(home.owner_scheduler_history_jsonl, parser.owner, parser._parse_run, read_only=True)
    # 完整时原路径只读取账本锚点与 SQLite 续点。保留到期判断、资产刷新和留存维护的独立入口。
    started = time.monotonic()
    deadline = started + STORAGE_LANE_SLICE_MS / 1000
    verified_at = started if now is None else now
    key = _history_coverage_key(index, home) if managed is None else None
    if (key is not None and time.monotonic() < deadline and previous is not None and previous.checkpoint.complete
            and not previous.checkpoint.stale and not previous.error and previous.coverage_key == key
            and 0 <= verified_at - previous.verified_at < _HISTORY_COVERAGE_RECHECK_SECONDS):
        return replace(previous, progressed=False) if previous.progressed else previous
    checkpoint = previous.checkpoint if previous else SchedulerHistoryCheckpoint(False, 0, 0, 0)
    progressed, error = False, ""
    try:
        before = checkpoint = index.checkpoint(deadline=deadline)
        if (not before.complete or before.stale or key is None or time.monotonic() >= deadline
                or key != _history_coverage_key(index, home) or time.monotonic() >= deadline):
            key = None
        # 首次追加也能留下完整但尚未清退旧代的投影。删除最后一个作业后，不能只等调度拍再处理。
        # 沿用同一片预算、锁与事务核实，不从结果签回执，也不把清退本身当作续片进展。
        if before.needs_catch_up(STORAGE_LANE_SLICE_BYTES) or (before.complete and before.stale):
            result = index.maintain(
                max_bytes=STORAGE_LANE_SLICE_BYTES, deadline=deadline, io_deadline=deadline, checkpoint=before,
            )
            if result["rounds"]:
                checkpoint = SchedulerHistoryCheckpoint(
                    complete=result["complete"], cursor=result["cursor"], size=result["size"],
                    generation=result["generation"], rebuilt_at=result["rebuilt_at"], stale=result["stale"],
                )
        progressed = ((checkpoint.generation, checkpoint.cursor) > (before.generation, before.cursor)
                      or previous is not None and (checkpoint.generation, checkpoint.cursor) >
                      (previous.checkpoint.generation, previous.checkpoint.cursor))
    except (OSError, ValueError, sqlite3.Error) as exc:
        key = None
        error = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
        # 争用或读取失败不发表完整覆盖；保留最后已观察的续点供诊断。
        checkpoint = SchedulerHistoryCheckpoint(
            False, checkpoint.cursor, checkpoint.size, checkpoint.generation, checkpoint.rebuilt_at, checkpoint.stale,
        )

    current = time.monotonic() if now is None else now
    logged_at = previous.logged_at if previous else None
    changed = (previous is None or checkpoint.generation != previous.checkpoint.generation
               or checkpoint.complete != previous.checkpoint.complete)
    pending = not checkpoint.complete
    if ((pending and (changed or logged_at is None or current - logged_at >= log_interval_seconds))
            or (not pending and previous and previous.history_pending)):
        _logger.info(
            "SCHEDULER_HISTORY_INDEX_%s generation=%d cursor=%d size=%d rebuilt_at=%s owner=%s error=%s",
            "PENDING" if pending else "COMPLETE", checkpoint.generation, checkpoint.cursor, checkpoint.size,
            checkpoint.rebuilt_at, parser.owner["id"], error,
        )
        logged_at = current
    return SchedulerHistoryMaintenance(checkpoint, progressed, logged_at, error, key, verified_at)


@contextmanager
def owner_maintenance_target(owner_home: str | Path, *, writing: bool = True):
    """发现页可能过期。实际写片沿原账号事务复核注册状态与目录身份，不在归档后补建家目录。"""
    home = Path(owner_home)
    if home.parent.parts[-2:] != ("owners", "local") or home.name == "main":
        yield True
        return
    if not home.is_dir():
        yield False
        return

    from ..plugin_host.errors import HostAPIError
    from ..plugin_host.owner_context import validate_local_user_id
    from .local_user_store import LocalUserStore

    try:
        uid = validate_local_user_id(home.name)
    except HostAPIError:
        # 非注册表编号的旧本地 owner 仍沿原维护语义。
        yield True
        return
    store = LocalUserStore(home.parents[2])
    record = store.read_record(uid)
    if record is None:
        # 历史普通本地 owner 可能从未登记，不能给只读发现创建账号锁或跳过其存量维护。
        yield store.deletion_receipt(uid) is None and home.is_dir()
        return
    with pin_maintenance_scope(None), store.locked(("local_users", f"{uid}.json")) if writing else nullcontext():
        if writing:
            record = store.read_record(uid)
        if record is None or record["user"]["status"] not in {"enabled", "disabled"}:
            yield False
            return
        try:
            identity = store.directory_identity(("owners", "local", uid))
        except FileNotFoundError:
            identity = None
        yield identity is not None and identity == record["provision"].get("home_identity")


def owner_maintenance_due(owner_home: str | Path, *, now: float | None = None) -> bool:
    from . import kept_files

    home = Path(owner_home)
    with owner_maintenance_target(home, writing=False) as current_owner:
        if not current_owner:
            return False
    # 期限的几处来源各自要问本人库里的见证，这一次只开一回库。
    with kept_files.readonly_probe_scope(home, scope="user"):
        return _maintenance_due(home, float(now if now is not None else time.time()))


# 函数用途: 摘要只比较相等，保留策略和各库都必须来自当前户。
def _daily_digest(values):
    return hashlib.sha256(json.dumps(values, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


# 函数用途: 只查有索引的边界和空表；有未能确定年龄的内容就交回明天的正常维护。
def _daily_runtime(root):
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import one_read_snapshot
    from . import kept_files

    with ExitStack() as reads:
        # 在排期探针里借已有连接。末片仍在 working_on 内，另开普通探针会把冷户写连接停放下来。
        probing, db = kept_files.current_readonly_probe_connection(root)
        if not probing:
            reader = RuntimeRepository(root / 'runtime.db', read_only=True, existing_only=True)
            db = reads.enter_context(reader._runtime_connection())
        if db is None:
            return None
        reads.enter_context(one_read_snapshot(db))
        # 日常唤醒会写 metadata，检查点又会改变主库和 WAL，二者都不是业务代次。
        # 1208 不认识新回执，仍会写任务/执行行和关闭时间。首尾各取一行，不统计历史总数。
        facts = db.execute("""
            SELECT (SELECT closed_at FROM task_runs ORDER BY closed_at LIMIT 1),
                   (SELECT closed_at FROM task_runs ORDER BY closed_at DESC LIMIT 1),
                   EXISTS(SELECT 1 FROM agent_runs WHERE status='created'),
                   EXISTS(SELECT 1 FROM resource_locks),
                   EXISTS(SELECT 1 FROM tool_operations),
                   EXISTS(SELECT 1 FROM runtime_events),
                   EXISTS(SELECT 1 FROM tool_operation_tombstones),
                   EXISTS(SELECT 1 FROM tool_operation_result_blobs),
                   EXISTS(SELECT 1 FROM kept_files),
                   EXISTS(SELECT 1 FROM telemetry_task_calls),
                   EXISTS(SELECT 1 FROM telemetry_segments),
                   EXISTS(SELECT 1 FROM gateway_history_facts),
                   EXISTS(SELECT 1 FROM model_usage_events),
                   EXISTS(SELECT 1 FROM sessiontasklist_entries),
                   EXISTS(SELECT 1 FROM threadlist_entries),
                   EXISTS(SELECT 1 FROM outbox_entries),
                   EXISTS(SELECT 1 FROM ch_delivery_pending)
        """).fetchone()
        oldest = facts[0]
        if any(facts[2:]) or (oldest is not None and not _daily_valid_date(oldest)):
            return None
        tail = []
        for sql in ("SELECT rowid,task_id,updated_at FROM tasks ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,agent_run_id,updated_at,status FROM agent_runs ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,task_run_id,updated_at,status FROM task_runs ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,record_id,created_at FROM llm_call_records ORDER BY rowid DESC LIMIT 1"):
            tail.append(tuple(db.execute(sql).fetchone() or ()))
        # 索引先按户升序、再按时间降序。两个端点同户才可把末项作为整库时间下界。
        newest_call = db.execute("SELECT owner_id,created_at,record_id FROM llm_call_records "
                                 "ORDER BY owner_id,created_at DESC,record_id DESC LIMIT 1").fetchone()
        oldest_call = None
        if newest_call is not None:
            first = db.execute("SELECT owner_id,created_at,record_id FROM llm_call_records "
                               "ORDER BY owner_id DESC,created_at,record_id LIMIT 1").fetchone()
            if newest_call[0] != first[0] or not _daily_valid_date(first[1]):
                return None
            oldest_call = first[1]
            tail.extend((tuple(newest_call), tuple(first)))
        changes = db.execute("SELECT family,enabled,changes,switched_ns FROM kept_families "
                             "ORDER BY family LIMIT ?", (STORAGE_LANE_SLICE_ENTRIES + 1,)).fetchall()
        if len(changes) > STORAGE_LANE_SLICE_ENTRIES:
            return None
        identity = os.lstat(root / 'runtime.db')
        generation = _daily_digest((identity.st_dev, identity.st_ino, tuple(facts[:2]), tail,
                              [tuple(row) for row in changes]))
        return generation, oldest, oldest_call


# 函数用途: 无效的日期撤销排期证明，超长整数也不能影响其它通道。
def _daily_valid_date(value):
    return type(value) in (int, float) and 0 < value < math.inf


# 函数用途: 除本次维护回执自身外，按状态库已提交的逻辑版本认代，关 WAL 不会无故换代。
def _daily_state(root):
    from ..io.readonly_sqlite import readonly_sqlite_connection

    path = root / 'owner_state.sqlite3'
    try:
        identity = os.lstat(path)
    except FileNotFoundError:  # absent: 尚未迁入的所有者只有原维护文件
        return ()
    with readonly_sqlite_connection(path, stable_wal_snapshot=True, require_private_directory=False) as db:
        row = db.execute("""SELECT epoch,committed_rev - COALESCE(
            (SELECT rev FROM meta WHERE domain=?),0) FROM owner_header WHERE id=1""",
                         (CoreStateIO.maintenance.domain.name,)).fetchone()
        if row is None:
            raise ValueError('OWNER_STATE_HEADER_MISSING')
        return identity.st_dev, identity.st_ino, *row


# 函数用途: 只看固定层级、有上限的名字，未知子树的年龄不能由父目录时间代替。
def _daily_contents(root, parts):
    return tuple(list_names_beneath(root, parts, limit=STORAGE_LANE_SLICE_ENTRIES + 1))


# 函数用途: 非按文件年龄清理的目录只承认空来源；带业务记录的通道没有下界时明天照常走。
def _daily_other_lanes(root):
    empty = ('agents', 'artifacts', 'audit', 'capability_requests', 'compact/conversations',
             'conversations', 'data/artifact_backups', 'data/private_interactions', 'data/scheduler',
             'logs', 'runs', 'sessions', 'tasks', 'workspace')
    for name in empty:
        if _daily_contents(root, tuple(name.split('/'))):
            return False
    allowed = {
        'compact': {'conversations'},
        'trash': {'.memory-retention-v2.lock'},
    }
    if any(set(_daily_contents(root, (name,))) - names for name, names in allowed.items()):
        return False
    for name in ('memory/candidates.jsonl', 'memory/ops.jsonl'):
        info = os.lstat(root / name)
        if info.st_size or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
    return True


# 函数用途: 按扫描器同一时间字段读小活动审计文件，老分段和不明记录走下一日原通道。
def _daily_audit(root):
    from ..audit.paths import audit_segment_matches
    from ..memory_store.retention_scan import _timestamp as audit_timestamp

    path = root / 'audit_log.jsonl'
    names = _daily_contents(root, ())
    if len(names) > STORAGE_LANE_SLICE_ENTRIES or any(
            audit_segment_matches(path, root / name) or name.startswith('runtime.db.corrupt.') for name in names):
        return None
    data = read_bytes_beneath(root, ('audit_log.jsonl',), max_bytes=STORAGE_LANE_SLICE_BYTES)
    if data is None:
        return (), None
    first = None
    for line in data.splitlines():
        row = json.loads(line)
        stamp = audit_timestamp(row.get('timestamp')) if isinstance(row, dict) else None
        if stamp is None:
            # 原清理器永久保留无可解析时间戳的行。
            continue
        if not math.isfinite(stamp):
            return None
        first = min(first, stamp) if first is not None else stamp
    return hashlib.sha256(data).hexdigest(), first


# 函数用途: 缓存和临时文件以自身修改时刻到龄，包含就地改写；不沿目录或文件链接取证。
def _daily_leaves(root, name):
    from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
    from ..common.settled_files import settled_answer

    names = settled_answer(f'daily leaves\0{root}\0{name}', (root / name,), lambda: _daily_contents(root, (name,)))
    if len(names) > STORAGE_LANE_SLICE_ENTRIES:
        return None
    leaves = []
    for leaf in names:
        info = os.lstat(root / name / leaf)
        signature = cache_stat_signature(info)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not cache_entry_trustworthy(max(signature[3:]))):
            return None
        leaves.append((leaf, signature))
    return _daily_digest(leaves), min((stamp[3] / 1e9 for _, stamp in leaves), default=None)


# 函数用途: 从本轮最后的业务写之后取各库代次和最早到期时刻，不把文件戳当作跨检查点的库版本。
def _daily_sources(root):
    from ..common.settled_files import settled_answer
    from ..memory_store.retention_scan import _load_policy
    from .owner_quota import _QUOTA_LEDGER, _read_quota_ledger

    policy, error = settled_answer(f'daily policy\0{root}', (root / 'retention.json',),
                                   lambda: _load_policy(root / 'retention.json'))
    if error is not None or policy.legal_hold or not policy.maintenance_enabled or (
            policy.maintenance_interval_seconds != DAY_SECONDS):
        return None
    identity = os.lstat(root)
    if not stat.S_ISDIR(identity.st_mode):
        return None

    # 函数用途: 配额只记结清的修订号，不在进程里保留对账目录表。
    def revision():
        ledger = _read_quota_ledger(root)
        cursor = ledger.get('reconcile_cursor')
        if (ledger.get('dirty_since') is not None or ledger.get('reservations')
                or not isinstance(cursor, dict) or cursor.get('complete') is not True):
            return None
        return ledger['revision']

    number = settled_answer(f'daily quota\0{root}', (root / _QUOTA_LEDGER,), revision)
    if number is None:
        return None
    # 看目录的那一刻就必须已放稳。没放稳的只用这次列出的事实，不缓存它。
    folders = ('agents', 'artifacts', 'audit', 'capability_requests', 'compact', 'compact/conversations',
               'conversations', 'data/artifact_backups', 'data/private_interactions', 'data/scheduler',
               'logs', 'memory/candidates.jsonl', 'memory/ops.jsonl', 'runs', 'sessions', 'tasks', 'trash', 'workspace')
    if not settled_answer(f'daily roots\0{root}', tuple(root / name for name in folders),
                          lambda: _daily_other_lanes(root)):
        return None
    names = settled_answer(f'daily data\0{root}', (root / 'data',), lambda: _daily_contents(root, ('data',)))
    if set(names) - {
            'maintenance.json', 'maintenance.json.lock', 'retention_scan_cursor.json',
            'retention_scan_cursor.json.lock', 'artifact_backups', 'retired_business',
            'scheduler', 'private_interactions'}:
        return None
    facts = [identity.st_dev, identity.st_ino, number, asdict(policy)]
    # 版本只覆盖业务事实，配额对账本身和维护回执的重新发表不算用户写入。
    for filename in ('runtime.db', 'owner_state.sqlite3'):
        files = (root / filename, root / (filename + '-wal'), root / (filename + '.recovery-intent.json'))
        if filename == 'runtime.db':
            runtime = settled_answer(f'daily runtime\0{root}', files, lambda: _daily_runtime(root))
            if runtime is None:
                return None
        else:
            facts.append(settled_answer(f'daily state\0{root}', files, lambda: _daily_state(root)))
    audit = settled_answer(f'daily audit\0{root}', (root / 'audit_log.jsonl', root),
                           lambda: _daily_audit(root))
    # 取任务保留期作保守下界，物理树退役还要等回收站和另外两个维护周期。
    until = None
    if runtime[2] is not None and policy.audit_days > 0:
        until = runtime[2] + policy.audit_days * DAY_SECONDS
    for source, days in ((runtime[:2], policy.completed_task_days), (audit, policy.security_audit_days),
                         (_daily_leaves(root, 'cache'), policy.cache_days), (_daily_leaves(root, 'tmp'), policy.tmp_days)):
        if source is None:
            return None
        version, earliest = source
        facts.append(version)
        if earliest is not None and days > 0:
            due = earliest + days * DAY_SECONDS
            until = min(until, due) if until is not None else due
    return _daily_digest(facts), until


# 函数用途: 排期证明不可读只撤销省略资格，维护本身仍由原流程处置。
def _daily_generation(root):
    try:
        return _daily_sources(root)
    # keep: 只读排期取证失败不能阻断刚成功的维护或把损坏的来源当成空库。
    except (OSError, ValueError, sqlite3.Error, RuntimeError, OverflowError, TypeError) as exc:
        _logger.warning('DAILY_REVIEW_UNAVAILABLE path=%s error=%s，保留原每日排期', root, exc)
        return None


# 函数用途: 回执和配额最后写完后重新观察业务代次；只读时可直接复用这一代文件上的查询。
def _daily_confirmed(root, review):
    checked = review.get('checked_at')
    return (_daily_valid_date(checked)
            and _daily_generation(root) == (review.get('generation'), review.get('earliest_at')))


# 函数用途: 仅已结清的每日轮次发表证据，缺一条通道就明确按明天排期。
def _record_daily_review(root: Path, marker: dict):
    marker.pop('daily_review', None)
    if (marker.get('maintenance_partial') is not False or marker.get('status') != 'success'
            or marker.get('apply_outcome') != 'applied' or marker.get('isolated_error_count') != 0
            or marker.get('retention_scan_partial') is not False or marker.get('legal_hold') is not False):
        return
    anchor = marker.get('last_daily_cleanup_at')
    if not _daily_valid_date(anchor):
        return
    proof = _daily_generation(root)
    generation, until = proof if proof is not None else (None, anchor + DAY_SECONDS)
    marker['daily_review'] = {'epoch': marker['maintenance_epoch'], 'generation': generation,
                              'earliest_at': until, 'checked_at': anchor}


# 函数用途: 只保留本轮已经实际走到的日期，避免正常连省几天被时钟跳跃保护误认为长停机。
def _reviewed_daily_anchor(root: Path, marker: dict, current: float, last: float) -> float:
    from ..common.settled_files import settled_answer

    review = marker.get('daily_review')
    if (not isinstance(review, dict) or marker.get('maintenance_partial') is not False
            or review.get('epoch') != marker.get('maintenance_epoch') or review.get('checked_at') != last
            or not isinstance(review.get('generation'), str)):
        return last
    until = review.get('earliest_at')
    if 'earliest_at' not in review or (until is not None and not _daily_valid_date(until)) or last > current:
        return last
    # 日期由本次完整轮的绝对时间推得。只在真正核过的一天前进，绝不刷新七天上限。
    dates = settled_answer(f'daily dates\0{root}\0{last}\0{review["generation"]}', (), set)
    previous = max(dates.copy(), default=last)
    # 每天最多前进一次。第七天即使业务未变也必须全量自愈。
    weekly = last + timedelta(weeks=1).total_seconds()
    if (current < previous + DAY_SECONDS or current > previous + 2 * DAY_SECONDS
            or current >= weekly or (until is not None and current >= until)):
        return previous
    if _daily_generation(root) != (review['generation'], until):
        return previous
    dates.add(previous + DAY_SECONDS)
    return previous + DAY_SECONDS


# 函数用途: 排期只记完整轮的日期和版本。写者在取得写门后另取原件，不用此处的只读结论。
def maintenance_schedule_marker(home: Path) -> dict:
    from ..common.settled_files import settled_answer

    path = _maintenance_state_path(home)
    files = (home, path, home / 'owner_state.sqlite3', home / 'owner_state.sqlite3-wal',
             home / 'runtime.db', home / 'runtime.db-wal', home / 'runtime.db.recovery-intent.json',
             home / 'owner_state.sqlite3.recovery-intent.json')
    fresh = None

    # 函数用途: 大游标和待办不进缓存，留在原维护状态里，续片仍读原件。
    def look():
        nonlocal fresh
        fresh = _read_fts_maintenance_state(path)
        review = fresh.get('daily_review')
        if (not isinstance(review, dict) or not isinstance(review.get('generation'), str)
                or fresh.get('maintenance_partial') is not False or not isinstance(fresh.get('storage_maintenance'), dict)
                or _independent_maintenance_pending(fresh)
                or fresh.get('local_store_fts_upgrade') or _storage_fence_lagging(fresh)
                or review.get('epoch') != fresh.get('maintenance_epoch')):
            return None
        storage = fresh['storage_maintenance']
        observation = _active_quota_observation(storage)
        if (maintenance_fence(fresh) != maintenance_fence(storage) or storage.get('quota_reconciliation')
                or (isinstance(observation, dict) and observation.get('quota_retry_at'))
                or not _daily_confirmed(home, review)):
            return None
        return {key: fresh[key] for key in (
            'last_daily_cleanup_at', 'last_attempt_at', 'last_success_at', 'clock_gap_preserved_at',
            'maintenance_epoch', 'maintenance_partial', 'schema_generation', 'daily_review',
            'maintenance_independent_attempt_at') if key in fresh}

    cached = settled_answer(f'maintenance schedule\0{home}', files, look)
    if cached is not None:
        return cached
    return fresh if fresh is not None else _read_fts_maintenance_state(path)


def _maintenance_due(home: Path, current: float) -> bool:
    from ..local_storage.fts_upgrade import next_upgrade_at

    try:
        previous = maintenance_schedule_marker(home)
    except CoreStateIO.AccessDenied as exc:
        if CoreStateIO.maintenance.route(_maintenance_state_path(home)).scoped:
            raise
        _logger.warning("%s: 本户维护状态不可用；保留原件，等待下次核验", exc.code)
        return False
    maintenance_fence(previous)
    maintenance_fence(previous.get('storage_maintenance', {}))
    # 已开始未完成的退役迁移按退避自行到期；尚无收据时随下一次到期维护开始，不打乱维护节奏。
    if home.is_dir() and retirement_due(home, now=current, started_only=True):
        return True
    due = next_upgrade_at(home, previous, current)
    if due is not None and due <= current:
        return True
    retention_due = owner_retention_maintenance_at(home, now=current, marker=previous)
    return retention_due is not None and retention_due <= current


def _retention_maintenance_due(
    owner_home: str | Path,
    *,
    now: float | None = None,
) -> bool:
    current = float(now if now is not None else time.time())
    due = owner_retention_maintenance_at(owner_home, now=current)
    return due is not None and due <= current


def _last_daily_cleanup_at(marker: dict[str, Any]) -> float:
    # 旧状态仅记录留存尝试时间。读回后单独保留每日清理的起点，续扫不再推迟它。
    return _timestamp(marker.get('last_daily_cleanup_at', marker.get('last_attempt_at')))


def _daily_cleanup_due(owner: Path, previous: dict[str, Any], current: float) -> bool:
    last_cleanup = _last_daily_cleanup_at(previous)
    if last_cleanup <= 0:
        return True
    policy = read_json_object_report(owner / 'retention.json', context='owner_maintenance.policy').payload
    interval = _positive_interval(policy.get('maintenance_interval_seconds'))
    return current - last_cleanup >= interval and not _pin_scan_held(previous, current, interval)


def owner_retention_maintenance_at(
    owner_home: str | Path,
    *,
    now: float | None = None,
    marker: dict[str, Any] | None = None,
) -> float | None:
    """返回留存维护的绝对到期时间，包含已提交的停滞续片期限。"""
    from . import kept_files

    with kept_files.readonly_probe_scope(Path(owner_home), scope="user"):
        return _owner_retention_schedule(Path(owner_home), now=now, marker=marker)[0]


def _owner_retention_schedule(home: Path, *, now, marker) -> tuple[float | None, str]:
    from ..common.cleanup_calendar import cleanup_date
    from .owner_quota import owner_quota_reconcile_pending

    policy = read_json_object_report(
        home / "retention.json",
        context="owner_maintenance.policy",
    ).payload
    if not bool(policy.get("maintenance_enabled", True)):
        return None, ''
    interval = _positive_interval(policy.get("maintenance_interval_seconds"))
    if interval <= 0:
        return None, ''
    if marker is None:
        try:
            marker = _maintenance_marker(_maintenance_state_path(home), context="owner_maintenance.state")
        except CoreStateIO.AccessDenied as exc:
            if CoreStateIO.maintenance.route(_maintenance_state_path(home)).scoped:
                raise
            _logger.warning("%s: 本户维护状态不可用，暂缓排期", exc.code)
            return None, ''
    maintenance_fence(marker)
    maintenance_fence(marker.get('storage_maintenance', {}))
    last_attempt = _timestamp(marker.get("last_attempt_at"))
    current = float(now if now is not None else time.time())
    cleanup = original_cleanup = _last_daily_cleanup_at(marker)
    if interval == _DEFAULT_INTERVAL_SECONDS and not _storage_fence_lagging(marker):
        cleanup = _reviewed_daily_anchor(home, marker, current, cleanup)
    last = max(last_attempt, cleanup, _timestamp(marker.get('last_success_at')))
    due, reason = cleanup_date(last, marker.get('clock_gap_preserved_at'), current)
    if reason != 'ordinary':
        return due, reason
    if _storage_fence_lagging(marker):
        # 落后的storage快照是待偿欠账：立即到期，由完整维护丢弃旧续点并发表同轮快照，不等配额续片撞围栏。
        return current, ''
    pin_held = _pin_scan_held(marker, current, interval)
    anchor = last_attempt if pin_held else min(last_attempt, cleanup)
    if cleanup > original_cleanup:
        anchor = cleanup
    daily_at = max(current, anchor + interval) if anchor > 0 else current
    if pin_held and not _retention_policy_matches(home, marker):
        return current, ''
    retry_at = _partial_retry_at(marker, last_attempt)
    partial_at = _partial_continuation_at(marker, current, retry_at, pin_held=pin_held)
    if partial_at is not None and _only_source_recheck(marker):
        from ..conversation.usage_sources import UsageSourcePaths

        partial_at = UsageSourcePaths.owner_retry_at(home, current)
    if partial_at is not None and partial_at <= current:
        return current, ''
    # 新出现的配额欠账可以独立到期。已经尝试且停滞的配额欠账沿同一退避，避免锁忙时绕过它。
    storage = marker.get('storage_maintenance', {})
    pending = storage.get('pending_kinds')
    quota = storage.get('quota_reconciliation')
    quota_waiting = ((isinstance(pending, list) and 'cache_tmp_trash' in pending)
                     or (isinstance(quota, dict) and quota.get('complete') is False))
    quota_at = retry_at if quota_waiting and retry_at is not None and current < retry_at else None
    # 扫描已到尾但读不到目录：仍是脏账，不是同一时刻能继续推进的工作。
    observation = _active_quota_observation(storage)
    if isinstance(observation, dict) and _timestamp(observation.get('quota_retry_at')) > current:
        quota_at = _timestamp(observation['quota_retry_at'])
    if quota_at is None and owner_quota_reconcile_pending(home, require_ledger=True):
        return current, ''
    pressure_at = None
    if (_owner_pressure_for_root(home) or {}).get('level') in ('high', 'critical'):
        # 告急复做也给绝对时刻：定时器准点触发，不靠每分钟重算才发现已经到点。
        pressure_at = max(current, _maintenance_pressure_at(marker, last_attempt))
    return min(at for at in (daily_at, partial_at, quota_at, pressure_at) if at is not None), ''


# LLM: 期限只由这里列出的文件算出：维护状态（状态库连它的 -wal，或还没迁移的旧文件）、留存策略、配额设置和账本、退役收据，
#   以及有没有项目目录可做索引升级。给 _owner_retention_schedule、next_upgrade_at、retirement_retry_at 加新来源时要同步这里。
#   提问、对话、任务、唤醒都不在其中。本进程的索引升级提示另有到期检查（_note_due_owners）。
# 函数用途: 下次维护时刻所依据的文件此刻这一代的记号；都没变过就还是上次那个，期限不必重算。
def maintenance_deadline_generation(home: Path) -> object:
    from ..common.settled_files import settled_generation
    from ..local_storage.fts_upgrade import _WORKSPACES
    from .owner_quota import _QUOTA_LEDGER

    rows = home / "owner_state.sqlite3"
    return settled_generation(f"maintenance deadline\0{home}", (
        rows, rows.with_name(rows.name + "-wal"), _maintenance_state_path(home), home / "retention.json",
        home / "quota.json", home / _QUOTA_LEDGER, home.joinpath(*_RECEIPT), home.joinpath(*_WORKSPACES)))


def _maintenance_pressure_at(marker: dict, last_attempt: float) -> float:
    pressure_attempt = max(last_attempt, _timestamp(marker.get('maintenance_independent_attempt_at')))
    return pressure_attempt + _OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS


def _maintenance_pressure_due(home: Path, marker: dict, current: float, last_attempt: float) -> bool:
    return (current >= _maintenance_pressure_at(marker, last_attempt)
            and (_owner_pressure_for_root(home) or {}).get('level') in ('high', 'critical'))


# LLM: 续片只恢复本轮还没完成的通道。一条始终完成不了的通道（例如持续写入下的大线程索引重建：目录一变就从头扫）
#   会让这一轮永不结束，已完成的通道（包括 S2-2 的本库自证删除通道）再也排不上，runtime.db 与 local.db 只增不减。
#   本轮开始满一个默认维护周期就开新一轮：全部通道重新排入，游标原样保留，完成不了的通道从原位继续。
#   旧状态缺开始时刻、时刻非法或在当前之后（时钟回拨）时不打断本轮，只从当前时刻重新计时，至多晚一个周期开新一轮。
# 函数用途: 返回 (本轮是否已到最长时长, 本轮应记下的开始时刻)。
def _storage_lane_pass_anchor(state: dict[str, Any], now: float) -> tuple[bool, float]:
    import math

    started = state.get('pass_started_at')
    if type(started) not in (int, float) or not math.isfinite(started) or started > now:
        return False, now
    if now - started >= _STORAGE_LANE_PASS_MAX_SECONDS:
        return True, now
    return False, float(started)


def _pin_pacing(cursor: object) -> dict | None:
    """只接受规划器发表的已核验进度与实际失效来源。"""
    from ..memory_store.retention_scan import _PIN_CURSOR_KEY

    pin = cursor.get(_PIN_CURSOR_KEY) if isinstance(cursor, dict) else None
    pacing = pin.get('pacing') if isinstance(pin, dict) else None
    if not isinstance(pacing, dict):
        return None
    validated = pacing.get('progress', pacing.get('validated'))
    if type(validated) is not int or validated < 0:
        return None
    if not all(isinstance(pacing.get(key), str) and pacing[key]
               for key in ('generation', 'stale_source', 'stale_code')):
        return None
    return {**pacing, 'validated': validated}


def _record_pin_pacing(retention, payload, previous, config):
    from ..memory_store.retention_scan import (
        _CANDIDATE_NODES_CURSOR_KEY,
        _PIN_CURSOR_KEY,
        valid_fingerprint,
    )
    from ..settings.defaults import default_config_int

    cursor = getattr(retention, 'scan_cursor', {})
    pacing = _pin_pacing(cursor) if payload.get('retention_scan_partial') is True else None
    if pacing is None:
        payload.pop('retention_pin_pacing', None)
        pin = cursor.get(_PIN_CURSOR_KEY) if isinstance(cursor, dict) else None
        if (payload.get('retention_scan_partial') is True and isinstance(pin, dict)
                and pin.get('phase') in ('build', 'verify') and isinstance(fact := pin.get('pacing'), dict)
                and fact.get('stale_source') == fact.get('stale_code') == ''
                and fact.get('generation') == pin.get('token') and pin.get('token')
                and type(fact.get('progress')) is int and fact['progress'] > 0):
            payload['retention_pin_pacing'] = {'generation': pin['token'], 'validated': fact['progress']}
        return

    source = pacing['stale_source']
    code = pacing['stale_code']
    prior = previous.get('retention_pin_pacing')
    prior = prior if isinstance(prior, dict) else {}
    fingerprint = payload.get('retention_policy_fingerprint')
    same_invalidation = (valid_fingerprint(fingerprint) and fingerprint == previous.get('retention_policy_fingerprint')
                         and source == prior.get('source') and code == prior.get('code'))
    previous_validated = prior.get('validated')
    advanced = (pacing['generation'] == prior.get('generation') and type(previous_validated) is int
                and pacing['validated'] > previous_validated)
    previous_retries = prior.get('retries', 0)
    previous_retries = previous_retries if type(previous_retries) is int and previous_retries >= 0 else 0
    limit = getattr(config, 'owner_maintenance_pin_stall_retry_count', None)
    if type(limit) is not int or limit < 1:
        limit = default_config_int('owner_maintenance_pin_stall_retry_count', minimum=1)
    retries = min(limit, previous_retries + 1) if same_invalidation and not advanced else 0
    # 候选节点完成后仍保留历史计数及 mark 证明，只有未结或未知状态才属于独立待续。
    candidate = cursor.get(_CANDIDATE_NODES_CURSOR_KEY)
    settled_keys = {_PIN_CURSOR_KEY}
    candidate_status = candidate.get('status') if isinstance(candidate, dict) else None
    if candidate_status in ('complete', 'partial', 'cleanup'):
        settled_keys.add(_CANDIDATE_NODES_CURSOR_KEY)
    other_pending = cursor.keys() - settled_keys
    # 构建和核验阶段尚未发布引用视图，会话与快照续点不能单独推进。
    if cursor[_PIN_CURSOR_KEY].get('phase') in ('build', 'verify'):
        other_pending = {
            key for key in other_pending
            if not (isinstance(key, str) and key.startswith(('conversation:', 'snapshot:'))
                    and isinstance(cursor[key], dict))
        }
    payload['retention_pin_pacing'] = {
        'source': source, 'code': code, 'generation': pacing['generation'], 'validated': pacing['validated'],
        'retries': retries, 'parked': retries >= limit,
        'pin_only': not other_pending,
        'candidate_pending': candidate_status in ('partial', 'cleanup'),
        'next_action': '保留引用和正文；按续点自动复核变更来源，若持续停滞请核对来源可读性和写入状态。',
    }


def _retention_policy_matches(home: Path, marker: dict) -> bool:
    from ..memory_store.retention_scan import file_fingerprint, valid_fingerprint

    fingerprint = marker.get('retention_policy_fingerprint')
    return valid_fingerprint(fingerprint) and file_fingerprint(home / 'retention.json') == fingerprint


def _pin_scan_held(marker: dict, current: float, interval: int) -> bool:
    state = marker.get('retention_pin_pacing')
    if (marker.get('retention_scan_partial') is not True or not isinstance(state, dict)
            or state.get('pin_only') is not True or type(state.get('retries')) is not int or state['retries'] <= 0):
        return False
    last_attempt = _timestamp(marker.get('last_attempt_at'))
    if last_attempt <= 0:
        return False
    delay = interval if state.get('parked') is True else min(interval, _OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS)
    return current - last_attempt < delay


def _independent_maintenance_pending(marker: dict) -> bool:
    storage = marker.get('storage_maintenance', {})
    return (storage.get('continuation_pending', storage.get('partial')) is True
            or marker.get('local_store_events_maintenance', {}).get('partial') is True
            or _partial_store_cursor(marker, 'daily_archive_locks') is not None
            or _partial_store_cursor(marker, 'run_workspace_locks') is not None
            or marker.get('retention_pin_pacing', {}).get('candidate_pending') is True)


# LLM: 上轮partial确有推进（或旧状态无该键）照旧逐拍续作；连续两轮续点全同的partial距上次尝试满压力重排间隔才再续，
#   不改partial本身、配额待续或日周期规则。
# 函数用途: 返回已提交的未完成维护下次可续的绝对时间。
def _partial_continuation_at(
    marker: dict[str, Any], current: float, retry_at: float | None, *, pin_held: bool,
) -> float | None:
    if marker.get('maintenance_partial') is not True:
        return None
    if pin_held:
        if not _independent_maintenance_pending(marker):
            return None
        if (marker['retention_pin_pacing'].get('candidate_pending') is True
                and not isinstance(marker.get('candidate_node_continuation'), dict)):
            return current
    return retry_at if retry_at is not None else current


def _only_source_recheck(marker: dict[str, Any]) -> bool:
    """只有来源复核预约在等，才用短时隙代替停滞退避；不能替其它通道解锁。"""
    storage = marker.get('storage_maintenance')
    reports = storage.get('lane_reports') if isinstance(storage, dict) else None
    receipt = reports.get('usage_sources') if isinstance(reports, dict) else None
    if (not isinstance(receipt, dict) or receipt.get('deferred_reason') != 'source_recheck_paced'
            or receipt.get('complete') is not False or receipt.get('items') != 0 or receipt.get('bytes') != 0
            or receipt.get('errors') or storage.get('errors') or storage.get('deferred_reason')):
        return False
    # 禁用的 global_indexes 留在 pending_kinds，但没有本拍领域回执，也不单独触发续作。
    pending = storage.get('pending_kinds')
    if pending != ['usage_sources'] and ('global_indexes' in reports or pending not in (
            ['usage_sources', 'global_indexes'], ['global_indexes', 'usage_sources'])):
        return False
    return (not marker.get('retention_scan_partial')
            and not storage.get('capacity_maintenance_deferred') and not storage.get('capacity_source_cursor')
            and not (storage.get('candidate_read_index') or {}).get('pending')
            and not any(isinstance(storage.get(step), dict) and storage[step].get('pending') is True
                        for step in ('turn_file_pack', 'wake_ledger_pack', 'task_record_pack'))
            and not any((marker.get(key) or {}).get('partial') for key in
                        ('derived_records_pruned', 'local_store_events_maintenance', 'daily_archive_locks',
                         'run_workspace_locks')))


def _partial_retry_at(marker: dict[str, Any], last_attempt: float) -> float | None:
    if marker.get('maintenance_partial_stalled') is not True or _only_source_recheck(marker):
        return None
    partial_attempt = _timestamp(marker.get('maintenance_partial_attempt_at'))
    return max(last_attempt, partial_attempt) + _OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS


# LLM: 只取本轮可观察的推进事实：保留扫描游标、动作数、storage各通道游标/完成集/待续集/本轮计数与三类分页维护回执；
#   时刻键（*_at）、维护代次、压力快照与旧库改建事实回执（legacy_rebuild，是事实不是待办）不算推进。
#   摘要只供到期判断比对，不作删除许可或领域状态。
# 函数用途: 把partial维护本轮的推进事实压成可比对的摘要。
def _partial_progress_token(retention: OwnerRetentionPlan, payload: dict[str, Any]) -> str:
    def settled(value, path=()):
        if isinstance(value, dict):
            # Keep the original progress facts when these receipts gain diagnostic detail.
            diagnostic_keys = ()
            if path in (('derived_records_pruned', 'discovery_errors'),
                        ('local_store_events_maintenance', 'discovery_errors')):
                diagnostic_keys = ('errno', 'path')
            elif (path == ('storage_maintenance', 'lane_reports', 'local_events', 'errors')
                  and value.get('code') == 'local_store_discovery'):
                diagnostic_keys = ('errno',)
            return {key: settled(item, (*path, key)) for key, item in value.items()
                    if key not in diagnostic_keys and not (isinstance(key, str) and (
                        key.endswith('_at') or key in ('maintenance_epoch', 'pressure', 'legacy_rebuild',
                                                        'oldest_due_age_seconds')))}
        if isinstance(value, (list, tuple)):
            return [settled(item, path) for item in value]
        return value

    scan_cursor = getattr(retention, 'scan_cursor', {})
    pacing = _pin_pacing(scan_cursor)
    if pacing is not None:
        from ..memory_store.retention_scan import _PIN_CURSOR_KEY

        scan_cursor = {**scan_cursor, _PIN_CURSOR_KEY: {
            key: pacing[key] for key in ('validated', 'stale_source', 'stale_code')
        }}
    facts = {'scan_cursor': scan_cursor, 'actions': len(getattr(retention, 'actions', ())),
             **{key: payload.get(key) for key in ('storage_maintenance', 'derived_records_pruned',
                                                  'local_store_events_maintenance')}}
    for key in ('daily_archive_locks', 'run_workspace_locks'):
        if isinstance(payload.get(key), dict):
            facts[key] = payload[key]
    storage = facts.get('storage_maintenance')
    index = storage.get('candidate_read_index') if isinstance(storage, dict) else None
    if isinstance(index, dict):
        # 单片回执会在推进和锁忙之间变化，待续状态才属于跨片比较。
        facts['storage_maintenance'] = {
            **storage, 'candidate_read_index': {key: value for key, value in index.items() if key != 'advance_status'},
        }
    candidate = payload.get('candidate_node_continuation')
    if retention is None and isinstance(candidate, dict):
        facts['candidate_node_continuation'] = candidate
    material = json.dumps(settled(facts), sort_keys=True, default=str, separators=(',', ':'))
    return hashlib.sha256(material.encode('utf-8')).hexdigest()


def _record_partial_progress(retention, payload, previous, current, *, opaque_progress=False):
    from ..memory_store.candidates import CandidateIndexAdvance

    # 日周期仍以原留存尝试为锚点，重复欠账以实际最近续扫为退避起点。
    progress = _partial_progress_token(retention, payload) if payload.get('maintenance_partial') is True else ''
    index = payload.get('storage_maintenance', {}).get('candidate_read_index') or {}
    advanced = opaque_progress or index.get('advance_status') == CandidateIndexAdvance.ADVANCED
    payload['maintenance_partial_progress'] = progress
    payload['maintenance_partial_stalled'] = (not advanced and bool(progress)
                                               and progress == previous.get('maintenance_partial_progress')
                                               and not _only_source_recheck(payload))
    payload['maintenance_partial_attempt_at'] = current


def _legacy_task_pack_needed(owner: Path) -> bool:
    from ..common.nofollow_fs import _portable_directory, _supports_dir_fd
    from ..observability.task_call_retention import _LEGACY, _PACK_INDEX, _SEGMENTS

    # 空来源且无既有封段或索引时无需启动线程。未知来源仍交原写者核验。
    try:
        if any(list_names_beneath(owner, location, limit=1) for location in (_LEGACY, _SEGMENTS)):
            return True
        names = tuple(_PACK_INDEX[-1] + suffix for suffix in ('', '-journal', '-wal', '-shm'))
        if not _supports_dir_fd():
            parent = _portable_directory(owner, _PACK_INDEX[:-1], create=False)
            for name in names:
                try:
                    (parent / name).lstat()
                    return True
                except FileNotFoundError:
                    continue
        else:
            descriptor = open_directory_beneath(owner, _PACK_INDEX[:-1], require_dir_fd=True)
            try:
                for name in names:
                    try:
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                        return True
                    except FileNotFoundError:
                        continue
            finally:
                os.close(descriptor)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


# LLM: Gateway只依赖owner维护领域入口；可注入操作仍归原维护写者，签名适配不提供准入、重试或新写门。
# 函数用途: 将本拍owner、时刻与配置交给新旧维护操作，保留调用方原异常隔离规则。
def invoke_owner_maintenance(callback, home, *, now, config=None):
    return _call_retention_callback(callback, home, now=now, config=config)


#   维护状态只加键：apply_outcome / isolated_error_count / last_applied_at（旧文件缺这个键时按 0 起算）；
#   status 与 last_success_at 含义不变。写 maintenance.json 与审计属于副作用，都在 locked_json_path 内完成。
# LLM: LocalStore事件与派生记录只在原保留允许删除时推进，legal_hold/refused不新增删除；结果加到原effects。
# 函数用途: owner到期执行保留及辅助维护，写原结构化状态；未到期返回not_due。
def run_owner_retention_if_due(
    home: MyAgentHomePaths,
    *,
    now: float | None = None,
    include_global_indexes: bool = True,
    quota_max_ms: float | None = None,
    quota_max_entries: int | None = None,
    config: object = None,
) -> OwnerMaintenanceResult:
    from . import kept_files
    from .managed_owner_generation import require_managed_owner_generation

    require_managed_owner_generation("request_admission")
    current = float(now if now is not None else time.time())
    try:
        with CoreStateIO.maintenance.scope(_maintenance_state_path(home.owner_home_dir)):
            if not owner_maintenance_due(home.owner_home_dir, now=current):
                return OwnerMaintenanceResult(False, 'not_due')
            with owner_maintenance_target(home.owner_home_dir) as current_owner:
                if not current_owner:
                    return OwnerMaintenanceResult(False, 'not_due')
                with _drop_interrupted_store_round(home.owner_home_dir), kept_files.working_on(Path(home.owner_home_dir)):
                    return _run_due_retention(home, current, include_global_indexes, quota_max_ms, quota_max_entries, config)
    except CoreStateIO.AccessDenied as exc:
        _logger.warning("%s: 本户维护未完成；保留原件，等待下次核验", exc.code)
        return OwnerMaintenanceResult(False, exc.code)


def _preserve_clock_gap(path, previous, current):
    generation, epoch = expected = maintenance_fence(previous)
    payload = {**previous, 'schema_generation': generation, 'schema_version': 'owner-maintenance.v1',
               'maintenance_epoch': epoch + 1, 'last_attempt_at': current, 'last_daily_cleanup_at': current,
               'clock_gap_preserved_at': current,
               'clock_gap_preserved_count': previous.get('clock_gap_preserved_count', 0) + 1}
    storage = previous.get('storage_maintenance')
    if storage is not None and not _storage_fence_lagging(previous):
        require_maintenance_fence(storage, expected)
        payload['storage_maintenance'] = {**storage, 'maintenance_epoch': epoch + 1}
    _publish_marker(path, payload, expected)
    return OwnerMaintenanceResult(True, 'clock_gap_preserved')


def _run_due_retention(home, current, include_global_indexes, quota_max_ms, quota_max_entries, config):
    from . import kept_files

    state_path = _maintenance_state_path(home.owner_home_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with CoreStateIO.maintenance.writer(state_path, lock=locked_json_path) as current_pass:
        current_pass.first = None  # 到期探测不是本拍写入的前像。
        with kept_files.readonly_probe_scope(home.owner_home_dir):
            previous = (_legacy_maintenance_state(state_path) if current_pass.moved is False
                        else _read_fts_maintenance_state(state_path))
            maintenance_fence(previous)
            maintenance_fence(previous.get('storage_maintenance', {}))
            due_at, clock = _owner_retention_schedule(home.owner_home_dir, now=current, marker=previous)
        retention_due = due_at is not None and due_at <= current
        if clock == 'clock_gap_preserved':
            return _preserve_clock_gap(state_path, previous, current)
        if clock == 'clock_rollback':
            from ..memory_store.retention_scan import discard_future_execution_plan

            # 重新执行清理而不是沿用未来的分片、删除票据和重试时间；原写者围栏、统计与扩展字段仍在。
            if 'storage_maintenance' in previous and not _storage_fence_lagging(previous):
                require_maintenance_fence(previous['storage_maintenance'], maintenance_fence(previous))
            discard_future_execution_plan(home.owner_home_dir)
            previous = previous.copy()
            for key in ('last_attempt_at', 'last_daily_cleanup_at', 'last_success_at', 'last_applied_at',
                        'clock_gap_preserved_at', 'maintenance_independent_attempt_at', 'storage_maintenance',
                        'local_store_fts_upgrade', 'retention_pin_pacing', 'daily_archive_locks', 'run_workspace_locks',
                        'derived_records_pruned', 'local_store_events_maintenance'):
                previous.pop(key, None)
        retirement = None
        if retirement_due(Path(home.owner_home_dir), now=current):
            retirement = _advance_business_retirement_isolated(home, now=current)
        try:
            projection = _advance_local_fts_projection(home, previous, current)
        except PermissionError:
            if not retention_due:
                raise
            # 一个不可读的 FTS 候选保留原续点，仍让已到期的留存处理其他库。
            projection = None
        if not retention_due:
            if projection is None and retirement is not None:
                return OwnerMaintenanceResult(True, "business_retirement_" + retirement["state"])
            return _write_local_fts_projection(state_path, previous, projection)
        if _storage_fence_lagging(previous):
            from ..memory_store.retention_scan import release_owner_pin_builds

            release_owner_pin_builds(home.owner_home_dir)
            # 不续旧storage快照的游标与旧裁决：去掉后配额续片不再适用，本拍由保留服务重新判定，各通道从头开新一轮。
            previous = {key: value for key, value in previous.items() if key != 'storage_maintenance'}
        if projection is not None:
            previous = {**previous, 'local_store_fts_upgrade': projection}
        daily_due = clock == 'clock_resume' or _daily_cleanup_due(home.owner_home_dir, previous, current)
        archive_cursor = _partial_store_cursor(previous, 'daily_archive_locks')
        runs_cursor = _partial_store_cursor(previous, 'run_workspace_locks')
        if (not daily_due and _quota_only_continuation_due(home.owner_home_dir, previous, current)
                and ((archive_cursor is None and runs_cursor is None)
                     or (_retention_policy_matches(home.owner_home_dir, previous)
                         and previous.get('legal_hold') is False))):
            return _run_quota_continuation_slice(
                state_path, home, previous, current,
                quota_max_ms=quota_max_ms, quota_max_entries=quota_max_entries,
                config=config, include_global_indexes=include_global_indexes, archive_cursor=archive_cursor,
                runs_cursor=runs_cursor)
        retention = _call_retention_callback(
            apply_owner_retention,
            home,
            now=datetime.fromtimestamp(current, timezone.utc),
            config=config,
            scan_budget=True,
        )
        derived_prune = (_prune_local_store_derived_records(home.owner_home_dir,
                            now=datetime.fromtimestamp(current, timezone.utc),
                            cursor=_partial_store_cursor(previous, "derived_records_pruned"))
                         if _retention_deletion_safe(retention)
                         else _pending_derived_index(home, retention, previous, current))
        signals = _projection_signals(derived_prune)
        effects = {'last_daily_cleanup_at': _last_daily_cleanup_at(previous)}
        if daily_due:
            policy_missing = _retention_policy_missing(retention)
            if not policy_missing:
                reclaim_owner_orphan_lock_files(home)
            dropped_cache_keys, reclaim_error = ((0, 'MEMORY_RETENTION_POLICY_MISSING') if policy_missing
                                                 else _reclaim_text_vector_cache_orphans(home))
            effects.update(last_daily_cleanup_at=current, text_vector_cache_reclaimed=dropped_cache_keys,
                           text_vector_cache_reclaim_error=reclaim_error,
                           memory_archive_permissions=_tighten_archive_permissions(home),
                           run_closeout_backfill=_backfill_hung_runs(home, now=current))
        if daily_due or archive_cursor is not None:
            effects['daily_archive_locks'] = _daily_archive_lock_page(home, retention, current, archive_cursor)
        if daily_due or runs_cursor is not None:
            effects['run_workspace_locks'] = _run_workspace_lock_page(home, retention, current, runs_cursor, previous)
        # 共享索引的物理压缩由宿主级唯一通道（home_index_compact.run_global_index_compaction_slice）在任何 owner 的
        #   维护锁之外分页推进，这里不再压缩；两个键保留旧口径（恒为空）。
        effects.update(derived_records_pruned=derived_prune, indexes_compacted=[], indexes_compact_failed=[])
        local_cursor = _partial_store_cursor(previous, 'local_store_events_maintenance')
        local_events_ran = False
        if not _lane_deletion_safe('local_events', retention, home):
            effects['local_store_events_maintenance'] = {
                'executed': False, 'reason': 'legal_hold' if retention.legal_hold else 'retention_refused'}
        elif daily_due or local_cursor is not None:
            effects['local_store_events_maintenance'] = _run_owner_event_slice(
                home, now=current, config=config, cursor=local_cursor)
            local_events_ran = True
        first_errors = {}
        effects['storage_maintenance'] = run_owner_storage_maintenance_slice(
            home, previous, retention, now=current, quota_max_ms=quota_max_ms, quota_max_entries=quota_max_entries,
            state_locked=True, config=config, include_global_indexes=include_global_indexes,
            first_errors=first_errors,
            local_events_already_ran=local_events_ran,
            local_events_store_absent=_local_events_store_absent(effects.get('local_store_events_maintenance')))
        if projection is not None:
            effects['local_store_fts_upgrade'] = projection
        if daily_due:
            from ..assets.usage_store import run_owner_usage_maintenance_isolated
            effects['asset_usage'] = run_owner_usage_maintenance_isolated(home, now=current)
        report = _write_maintenance_result(state_path, retention, previous, current, effects,
                                           config=config, first_errors=first_errors)
        return replace(report, **signals)


# LLM: 全量拍与续作拍共用同一分页续点：上拍partial留下的cursor原样续扫，不从第一页重来；无欠账返回None从头开始。
# 函数用途: 取上一拍某个分页维护的未完成续点。
def _partial_store_cursor(previous: dict[str, Any], key: str) -> dict | None:
    before = previous.get(key)
    if isinstance(before, dict) and before.get("partial") is True and isinstance(before.get("cursor"), dict):
        return before["cursor"]
    return None


def _daily_archive_lock_page(home, retention, current, cursor):
    from ..conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from ..gateway_parts.io import try_existing_file_transition_at
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from .daily_archive_locks import ArchiveLockMaintenance, settle_daily_archive_locks

    scoped = _default_identity_home(home)
    # These are writer serialization files, not content. Never infer an owner's retention permission
    # from the file name, a previously returned cursor, or an unrelated owner/partial decision.
    if not _own_store_deletion_safe(retention, scoped):
        return {"partial": False, "cursor": {}, "retired": 0, "scanned": 0, "kept": {"policy_unverified": 1}}
    ports = ArchiveLockMaintenance(directory_page, try_existing_file_transition_at,
                                   readonly_sqlite_connection, THREAD_SETTLE_GRACE_SECONDS)
    return settle_daily_archive_locks(scoped, cursor, now=current, ports=ports)


def _run_task_unsettled(store, task_id, cutoff):
    """Return "" only when the run's task link is closed, quiet, and nothing can still stop or resume it."""

    from ..conversation.models import THREAD_TASK_LINK_INACTIVE_STATUSES
    from ..conversation.task_promotion import conversation_thread_execution_state

    link, error = store.tasks.load_report(task_id)
    if error is not None or link is None:
        return "task_unverified"
    # interrupted and blocked stay resumable (conversation/models.py), so only the closed set settles.
    if link.status not in THREAD_TASK_LINK_INACTIVE_STATUSES:
        return "task_open"
    path = store.storage.task_path(task_id)
    try:
        changed = os.lstat(path).st_mtime
    except FileNotFoundError:
        # 已结算并打包进本户月段的记录：用打包修订记下的原 mtime（只有静置满宽限的记录才会被打包）。
        from . import read_packed_task_files

        try:
            packed = read_packed_task_files((path,)).get(path)
        except OSError:  # keep: task_unverified, counted by the page; the run stays loose for the next pass
            return "task_unverified"
        if packed is None:
            return "task_unverified"
        changed = packed.mtime_ns / 1_000_000_000
    except OSError:  # keep: task_unverified, counted by the page; the run stays loose for the next pass
        return "task_unverified"
    if changed > cutoff:
        return "recent_or_changed"
    loader = (
        store.threads.load_report_uncached
        if isinstance(store.threads, ThreadStore)
        else store.threads.load_report
    )
    thread, error = loader(link.thread_id)
    if error is not None or thread is None:
        return "task_unverified"
    if task_id in thread.active_task_ids:
        return "task_open"
    # The control service treats a completed task as still executing while a policy or claim names it
    # (gateway_parts/control_service.py:2527-2571 via task_promotion.conversation_thread_execution_state).
    execution = conversation_thread_execution_state(store, link.thread_id)
    if execution.get("state_available") is not True or task_id in execution.get("running_task_ids", ()):
        return "execution_pending"
    for target in ("task", "request"):
        try:
            pending, errors = store.guidance.pending_report(target, task_id, limit=1)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
            return "guidance_pending"
        if pending or errors:
            return "guidance_pending"
    try:
        wakes, errors = store.wakes.pending_report(limit=0, thread_id=link.thread_id)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
        return "wake_pending"
    if errors or any(signal.root_task_id == task_id for signal in wakes):
        return "wake_pending"
    return ""


def _run_link_store(owner, record):
    """The one conversation store a run's identity names for its task link, or (None, reason) to keep the run.

    The record (run_workspace.RUN_TASK_LINK_STORE_KEY, relative to the owner home) is the store of the agent that ran
    it; the scheduler's _prepare_task_link bound the link in that store, so it is read and no other. A run made before
    this release has no record: its link is in one of the owner's workspace stores (census Q88A: 1 of 2 on Feishu;
    local/main has 137) and the run is kept rather than searched for. run_workspace.json is writable by the run, so a
    record that is not a relative path inside the owner home cannot prove this owner's link."""
    if record is None:
        return None, 'task_link_store_unnamed'
    parts = PurePosixPath(record).parts if isinstance(record, str) else ()
    if not parts or PurePosixPath(record).is_absolute() or '..' in parts:
        return None, 'task_link_store_invalid'
    return owner.joinpath(*parts), ''


# 函数用途: 退役已结算后台运行工作区的8把空写锁；结算依据取本户任务链接、调度库与执行状态，任何不明即保留。
def _run_workspace_lock_page(home, retention, current, cursor, previous):
    import math

    from ..conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from ..gateway_parts.io import try_existing_file_transition_at
    from ..memory_archive.tool_output_retention import OWNER_TOOL_OUTPUT_RETENTION_DAYS
    from .run_workspace import repair_empty_workspace_state
    from .run_workspace_locks import (
        RunLockMaintenance,
        scheduler_busy_run_ids,
        settle_run_workspace_locks,
    )

    scoped = _default_identity_home(home)
    before = previous.get('run_workspace_locks') if isinstance(previous.get('run_workspace_locks'), dict) else {}
    since = before.get('since')
    if not _own_store_deletion_safe(retention, scoped):
        return {"partial": False, "cursor": {}, "retired": 0, "scanned": 0, "kept": {"policy_unverified": 1},
                **({"since": since} if isinstance(since, str) else {})}
    owner = Path(scoped.owner_home_dir)
    stores = {}

    def task_unsettled(task_id, cutoff, record):
        # Only a run that passed every cheaper check asks for its task proof: a pass with nothing to settle stays cheap.
        # store_tasks reads the month segment when the loose link in the named store is already packed.
        root, reason = _run_link_store(owner, record)
        if root is None:
            return reason
        if root not in stores:
            from ..conversation.store import ConversationStore

            stores[root] = ConversationStore(root, initialize=False)
        return _run_task_unsettled(stores[root], task_id, cutoff)

    # A run that called tools becomes a skeleton only when the tool-output lane retires its outputs, the owner's
    # tool_output_days after the run (the same value that lane reads), and it settles one grace later. The page looks
    # back that far, plus one day for its own daily cadence and one for the writer's UTC folder date.
    tool_output_days = owner_retention_override(scoped, 'tool_output_days', OWNER_TOOL_OUTPUT_RETENTION_DAYS)
    lookback_days = tool_output_days + math.ceil(THREAD_SETTLE_GRACE_SECONDS / 86400) + 2
    # 本版新建、已结算的纯骨架运行整目录打包进本户月段（run_dir_pack）；其余只退役六把空锁。
    # 有任何保全（全户或单任务）时上面已整页不做（_own_store_deletion_safe）。
    ports = RunLockMaintenance(directory_page, try_existing_file_transition_at, task_unsettled,
                               lambda: scheduler_busy_run_ids(owner), THREAD_SETTLE_GRACE_SECONDS, lookback_days,
                               repair_empty_state=repair_empty_workspace_state, pack=True)
    return settle_run_workspace_locks(scoped, cursor, now=current, since=since, ports=ports)


def _local_events_store_absent(report: dict[str, Any] | None) -> bool:
    return isinstance(report, dict) and report.get('executed') is False and report.get('reason') == 'no_local_store'


def sample_owner_short_bodies(home: Path, store, *, now: datetime, cursor=None) -> dict[str, Any]:
    """按需诊断一份已打开的 owner 库。只返回计数和内存续点，不触发 TTL 或任何定期工作。"""
    from ..local_storage.candidate_paths import local_store_database_candidate_exists
    from ..local_storage.records import _resolve_local_store_owner, sample_short_bodies
    from ..memory_store.retention_scan import (
        _derived_owner_pin_ids,
        current_retention_pins,
        release_owner_pin_builds,
    )
    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from . import LocalStoreMigration
    from .home_layout_v2 import owner_retention_view
    from .storage_migration import idle_foreground_window

    budget = RetentionScanBudget.default()
    idle = idle_foreground_window()
    if idle is None:
        return {"state": "foreground", "cursor": cursor}
    try:
        owner = Path(home).resolve()
        if (_resolve_local_store_owner(store.db_path) != owner
                or not local_store_database_candidate_exists(owner, store.db_path)
                or store.files_dir != store.root / "files"):
            return {"state": "unmanaged", "cursor": cursor}
        errors = []
        view = owner_retention_view(owner)
        pins, complete = current_retention_pins(view, (), errors, now=now, scan_budget=budget,
                                                batch=LocalStoreMigration.pin_batch(owner))
        if not complete or errors or not pins.complete:
            if errors or pins.deferred_reason == "legal_hold":
                release_owner_pin_builds(owner)
            return {"state": "references_pending", "cursor": cursor}
        protected = _derived_owner_pin_ids(view, pins)
        outcome = sample_short_bodies(store, now.timestamp(), pins, protected, idle, budget, cursor)
        if outcome.get("state") != "more":
            release_owner_pin_builds(owner)
        return outcome
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, OverflowError):
        return {"state": "unavailable", "cursor": cursor}


def _pending_derived_index(home, retention, previous, current):
    # A partial planner is not a failed or disabled policy. All write/delete
    # decisions still use the original planner; this path only fills its index.
    from ..local_storage.fts_upgrade import current_tick_budget

    if (current_tick_budget() is None or not retention.scan_partial
            or not retention.applied or retention.load_errors or not _own_store_deletion_safe(retention, home)):
        return {"executed": False, "reason": "retention_not_safe"}
    return _prune_local_store_derived_records(home.owner_home_dir, now=datetime.fromtimestamp(current, timezone.utc),
        cursor=_partial_store_cursor(previous, "derived_records_pruned"), index_only=True)


class _DerivedPinScanPending(OSError):
    """Policy read succeeded; the genuine reference proof still needs more work."""


def _derived_refs(home, now, tick):
    from ..common.log_redaction import redact_sensitive_text
    from ..memory_store.retention_scan import (
        _derived_owner_pin_ids,
        current_retention_pins,
        owner_protected_ref_ids,
    )
    from . import LocalStoreMigration
    from .home_layout_v2 import owner_retention_view

    if tick is None:
        return owner_protected_ref_ids(Path(home), now.timestamp())
    # 与 owner_protected_ref_ids 相同的来源和恢复根；仅为同户维护传入批身份。
    try:
        root = Path(home).resolve()
        view, errors = owner_retention_view(root), []
        pins, complete = current_retention_pins(view, (), errors, now=now,
                                                batch=LocalStoreMigration.pin_batch(root))
        if complete and pins.complete and not errors:
            return _derived_owner_pin_ids(view, pins)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        detail = redact_sensitive_text(str(exc))[:200]
        raise OSError(f"MEMORY_RETENTION_PIN_SOURCE_UNREADABLE ({type(exc).__name__}: {detail}): "
                      "本次未清理，请核对引用来源后继续维护。") from exc
    if errors:
        error = errors[0]
        source = redact_sensitive_text(error.message)[:300]
        reason = f"{error.error_code}: {source}"
    else:
        reason = pins.deferred_reason or "MEMORY_RETENTION_PIN_SCAN_PENDING"
    message = f"MEMORY_RETENTION_PIN_SOURCE_UNREADABLE ({reason}): 本次未清理，请续扫引用或修复不可读来源。"
    if not errors and reason in {"MEMORY_RETENTION_PIN_SCAN_PENDING", "pin_lock_busy"}:
        raise _DerivedPinScanPending(message)
    raise OSError(message)


def _prune_local_store_derived_records(home: Path, *, now: datetime, cursor=None, index_only=False) -> dict[str, Any]:
    with _drop_interrupted_store_round(home):
        return _prune_derived_page(home, now=now, cursor=cursor, index_only=index_only)


def _prune_derived_page(home, *, now, cursor, index_only):
    from ..local_storage.fts_upgrade import current_tick_budget
    from .storage_migration import idle_foreground_window

    owner_home = Path(home)
    tick = current_tick_budget()
    pending = None
    protected_refs = None
    # 引用未就绪时不选页；只确认还有一个真库，引用就绪后才按原游标顺序取库。
    with _store_discovery_page(owner_home, cursor, limit=0) as page_state:
        paths, errors = _local_store_database_paths(owner_home)
        if not paths:
            if errors:
                report = {"executed": False, "reason": "error", "counts_complete": False,
                          "error_type": errors[0]["error_type"], "discovery_errors": errors}
                if cursor is not None:
                    report.update(partial=True, cursor=_preserve_store_cursor(owner_home, cursor, page_state))
                return report
            return {"executed": False, "reason": "no_local_store"}
        try:
            if index_only:
                pending = _DerivedPinScanPending("MEMORY_RETENTION_PIN_SCAN_PENDING")
            else:
                protected_refs = _derived_refs(home, now, tick)
        except _DerivedPinScanPending as exc:
            pending = exc
        except OSError as exc:
            from ..contracts.diagnostics import redact_diagnostic_text

            # 引用证明未完成前没有执行选中库；保留传入续点，不能用尚未执行的position越页或丢回第一页。
            return {"executed": False, "reason": "error", "cursor": _preserve_store_cursor(owner_home, cursor, page_state),
                    "error_type": type(exc).__name__, "error_message": redact_diagnostic_text(str(exc))[:1024],
                    "next_action": "保留当前库续点，先续完引用证明或修复对应来源，再继续本轮维护。",
                    "partial": True}
        # Preparatory work uses a single owner-wide wall/foreground reservation and
        # the existing round-robin cursor. With no proof it may not enter TTL at all.
        page_limit = 1 if pending is not None else 8
        _extend_store_discovery_page(page_state, paths, errors, target_count=page_limit + 1)
        selected, position = _maintenance_store_page(paths, home, cursor, limit=page_limit)
    deadline = min(tick.deadline, _derived_index_deadline()) if tick is not None else None
    idle = idle_foreground_window() if deadline is not None and not tick.exhausted() else None
    results = []
    for path in selected:
        reservation = ((deadline, idle) if deadline is not None and idle is not None
                       and idle() and (not results or time.monotonic() < deadline) else None)
        if pending is None:
            # A small/closed store uses the original single scheduling probe;
            # never add a passive database open just to discover it was idle.
            item = _prune_derived_store(path, now=now, protected_refs=protected_refs,
                                        **({"reservation": reservation} if reservation is not None else {}))
            if item.pop("_index_spent", False):
                deadline = None
        else:
            item = (_prepare_derived_store(path, now, *reservation)
                    if reservation is not None and path.name == "local.db" else None)
            if item is None:
                item = {"executed": False, "reason": "error", "partial": True, "error_type": "OSError",
                        "error_message": str(pending), "next_action": "保留原件，等待完整引用证明。"}
        results.append(item)
    # 不能用短路 any：嵌套每个库的回执前必须取走全部临时提示。
    opened, next_store = False, ""
    for path, item in zip(selected, results, strict=True):
        opened |= item.pop("_projection_opened", False) is True
        if item.pop("_index_more", False) is True:
            next_store = path.relative_to(home).as_posix()
    result = results[0] if len(results) == 1 else {
        "executed": any(item["executed"] for item in results),
        "stores": [{"database": str(path.relative_to(home)), **item} for path, item in zip(selected, results, strict=True)],
        "deleted_ids": [value for item in results for value in item.get("deleted_ids", [])]}
    result.update(_maintenance_store_position(selected, home, results, position))
    if next_store:
        result["_projection_store"] = next_store
    if opened:
        result["_projection_opened"] = True
    if errors:
        result = {**result, "discovery_errors": errors, "counts_complete": False}
    return result


def _projection_signals(result):
    # Strip both hints before writing maintenance.json/enclosing receipts. Neither is a proof.
    return {"projection_opened": result.pop("_projection_opened", False) is True,
            "projection_store": result.pop("_projection_store", "")}


def _derived_index_deadline():
    return time.monotonic() + 0.035


def continue_derived_index(home, root, relative, idle, *, now):
    """Resume only a normal page's existing index, never the retention planner, K2a or a workspace sweep."""
    from ..local_storage.candidate_paths import local_store_database_candidate_exists
    from ..memory_store.retention_scan import _load_policy
    from .home_layout_v2 import owner_retention_view
    from .managed_owner_generation import require_managed_owner_generation

    deadline = _derived_index_deadline()  # include revalidation, open and commit in the same owner reservation
    parts = Path(relative).parts
    if not (parts in (("local_store", "local.db"), ("data", "local_store", "local.db"))
            or len(parts) == 6 and parts[:3] == ("workspace", "runtime", "workspaces")
            and parts[3] != ".." and parts[-2:] == ("local_store", "local.db")):
        return False
    path = root.joinpath(*parts)
    if not idle() or not is_real_directory_within(home, root) or not local_store_database_candidate_exists(root, path):
        return False
    require_managed_owner_generation("request_admission")
    policy, error = _load_policy(owner_retention_view(root).owner_retention_json)
    if error or not policy or not policy.maintenance_enabled or policy.legal_hold or policy.legal_hold_task_ids:
        return False
    if not idle():
        return False
    result = _prepare_derived_store(path, datetime.fromtimestamp(now, timezone.utc), deadline, idle, resume_only=True)
    return bool(result and result.get("_index_more"))


def _scan_phase(saved, large):
    job = json.loads(saved[0]) if saved else {}
    return ((large or bool(saved)) and job.get("phase", "reset") in {"reset", "scan"}
            and not (job.get("phase") == "scan" and job["position"] >= job["upper_rowid"]))


def _projection_preparation_report(result):
    report = {"executed": bool(result.get("reset_step") or result["scanned"]), **result}
    # 只补既有的可选说明，资格仍由调用者的保护引用、预算与当前事务决定。
    if result.get("reason_code") == "LOCAL_STORE_PROJECTION_WAIT":
        report["next_action"] = "本次索引准备已暂停，系统保留原件，下次维护按当前进度继续核对。"
    elif result.get("reason_code") == "LOCAL_STORE_PROJECTION_REQUIRES_PINS":
        report["next_action"] = "这部分不能单靠索引确认，系统会保留原件，等常规维护核全保护引用再处理。"
    return report


def _prepare_derived_store(path, now, deadline, idle, *, probed=False, resume_only=False):
    from ..local_storage.records import _ProjectionStore, prepare_derived_index

    if path.name != "local.db":
        return None
    try:
        # Incomplete pins cannot create, migrate or recover a missing database.
        # An already authorized caller can lend its scheduling hint, never a
        # permit: prepare_derived_index still rechecks the cursor in BEGIN IMMEDIATE.
        store = _ProjectionStore(path)
        # A fast retry already knows the store name, not its authority. Its first
        # write transaction itself requires a current committed cursor; no duplicate passive open.
        if not probed and not resume_only:
            with store._passive_connection() as conn:
                saved = conn.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
                if not _scan_phase(saved, saved or conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone()):
                    return None
        result = prepare_derived_index(store, now, deadline=deadline, idle=idle, resume_only=resume_only)
        return _projection_preparation_report(result)
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error, RuntimeError, OverflowError):
        return {"executed": False, "partial": True, "scanned": 0, "reason_code": "LOCAL_STORE_PROJECTION_UNAVAILABLE",
                "next_action": "本库未取得稳定的投影切片，保留原件并从已提交续点重试。"}


# 函数用途: 对一个已存在库执行带owner引用保护的派生TTL，普通故障保留可能部分写入事实。
def _prune_derived_store(db_path: Path, *, now: datetime, protected_refs=None, reservation=None) -> dict[str, Any]:
    try:

        from ..local_storage import LocalStore

        store = LocalStore(db_path)
        store.take_waiting_rows()
        with store._connection() as conn:
            large = conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone() is not None
            saved = conn.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
            resumable = saved is not None
        spent = False
        if reservation is not None and db_path.name == "local.db" and _scan_phase(saved, large):
            spent = True
            result = _prepare_derived_store(db_path, now, *reservation, probed=True)
            if (result.get("reason_code") != "LOCAL_STORE_PROJECTION_REQUIRES_PINS" or result["scanned"]
                    or protected_refs is None or not reservation[1]() or time.monotonic() >= reservation[0]):
                return {**result, "_index_spent": True}
            # Only this already-authorized caller can take the original pinned
            # bounded path for an opaque row or a nonstandard projection schema.
            # The pending-only entry point above never falls through to deletion.
        # 小库不靠投影准入，旧 local_store.sqlite3 也不在短正文域。
        result = store.prune_derived_records(now=now, protected_refs=protected_refs,
            _watch_projection=large and db_path.name == "local.db",
            **({"max_scan": 256, "max_delete": 256} if large or resumable else {}))
        return {"executed": True, **result, **({"_index_spent": True} if spent else {})}
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception as exc:
        return {"executed": False, "reason": "error", "error_type": type(exc).__name__, "side_effects_unknown": True,
                "reason_code": "LOCAL_STORE_PROJECTION_UNAVAILABLE",
                "next_action": "保留现有记录，核对本库及投影可读性后从上次已提交的续点继续维护。"}


_FIXED_STORE_CANDIDATES = (
    "data/local_store/local.db",
    "data/local_store.sqlite3",
    "local_store/local.db",
)


@dataclass
class _StoreDiscoveryRound:
    stamp: tuple[int, ...] | None = None
    workspaces: tuple[str, ...] = ()
    active_modes: set[tuple[bool, bool]] = field(default_factory=set)
    later_store: dict[tuple[bool, bool], Path] = field(default_factory=dict)


class _StorePageCursor(dict):
    """保持 maintenance.json 原游标结构与键序不变，仅在本轮发现期附着有序候选。"""

    __slots__ = ("_round",)

    def __init__(self, initial=(), *, round_state: _StoreDiscoveryRound | None = None) -> None:
        super().__init__(initial)
        self._round = round_state

    def __deepcopy__(self, memo) -> _StorePageCursor:
        copied = _StorePageCursor(
            {deepcopy(key, memo): deepcopy(value, memo) for key, value in self.items()},
            round_state=self._round,
        )
        memo[id(self)] = copied
        return copied


@dataclass
class _StoreDiscoveryPage:
    home: Path
    cursor: dict | None
    max_count: int
    round_state: _StoreDiscoveryRound | None = None
    mode_key: tuple[bool, bool] = (False, False)
    used_window: bool = False
    exhausted: bool = False
    stream: Any = None
    entries: list[Path] = field(default_factory=list)
    absent_pending: set[str] = field(default_factory=set)

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None


_STORE_DISCOVERY_WINDOW: ContextVar[_StoreDiscoveryPage | None] = ContextVar(
    "owner_store_discovery_window", default=None
)


@contextmanager
def _drop_interrupted_store_round(home: Path):
    completed = False
    try:
        yield
        completed = True
    finally:
        if not completed:
            from ..memory_store.retention_scan import set_owner_local_store_round

            set_owner_local_store_round(home, None)


@contextmanager
def _store_discovery_page(home: Path, cursor: dict | None, *, limit: int):
    page = _StoreDiscoveryPage(home=Path(home), cursor=cursor, max_count=limit + 1)
    token = _STORE_DISCOVERY_WINDOW.set(page)
    try:
        yield page
    finally:
        page.close()
        _STORE_DISCOVERY_WINDOW.reset(token)


def _preserve_store_cursor(home: Path, cursor: dict | None, page: _StoreDiscoveryPage) -> _StorePageCursor:
    from ..memory_store.retention_scan import set_owner_local_store_round

    preserved = deepcopy(cursor) if isinstance(cursor, _StorePageCursor) else _StorePageCursor(deepcopy(cursor or {}))
    if page.used_window and page.absent_pending:
        pending = [ref for ref in preserved.get("pending", ()) if ref not in page.absent_pending]
        preserved["pending"] = pending
        if isinstance(preserved.get("segment_cursors"), dict):
            active = {key: value for key, value in preserved["segment_cursors"].items() if key in pending}
            if active:
                preserved["segment_cursors"] = active
            else:
                preserved.pop("segment_cursors", None)
    if page.used_window and page.round_state is not None:
        preserved._round = page.round_state
        set_owner_local_store_round(home, page.round_state)
    return preserved


def _resolve_round_state(
    home: Path,
    cursor: dict | None,
    mode_key: tuple[bool, bool],
) -> _StoreDiscoveryRound:
    from ..memory_store.retention_scan import owner_local_store_round, set_owner_local_store_round

    round_state = cursor._round if isinstance(cursor, _StorePageCursor) else None
    if round_state is None:
        round_state = owner_local_store_round(home)
    if round_state is None:
        round_state = _StoreDiscoveryRound()
    elif cursor is None and mode_key in round_state.active_modes:
        round_state.active_modes.discard(mode_key)
        round_state.later_store.pop(mode_key, None)
        if not round_state.active_modes:
            round_state = _StoreDiscoveryRound()
    set_owner_local_store_round(home, round_state)
    return round_state


def _retire_discovery_mode(
    home: Path,
    position: dict | None,
    mode_key: tuple[bool, bool],
) -> None:
    from ..memory_store.retention_scan import owner_local_store_round, set_owner_local_store_round

    round_state = position._round if isinstance(position, _StorePageCursor) else None
    if round_state is None:
        round_state = owner_local_store_round(home)
    if isinstance(position, _StorePageCursor):
        position._round = None
    if round_state is not None:
        round_state.active_modes.discard(mode_key)
        round_state.later_store.pop(mode_key, None)
        if not round_state.active_modes:
            round_state.stamp = None
            round_state.workspaces = ()
            set_owner_local_store_round(home, None)


def _workspace_dir_stamp(workspaces: Path) -> tuple[int, int, int, int, int, int]:
    info = workspaces.lstat()
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink, info.st_size)


_StoreDiscoveryErrors = list[dict[str, str | int | None]]


def _ensure_round_workspaces(
    home: Path,
    round_state: _StoreDiscoveryRound,
    errors: _StoreDiscoveryErrors,
) -> None:
    workspaces = home / "workspace" / "runtime" / "workspaces"
    try:
        if not is_real_directory_within_or_raise(home, workspaces):
            round_state.stamp = None
            round_state.workspaces = ()
            round_state.later_store.clear()
            return
        stamp = _workspace_dir_stamp(workspaces)
        if round_state.stamp != stamp:
            with os.scandir(workspaces) as entries:
                names = tuple(sorted(entry.name for entry in entries))
            round_state.stamp = stamp
            round_state.workspaces = names
            round_state.later_store.clear()
    except OSError as exc:
        errors.append({"source": "workspace_scan", "error_type": type(exc).__name__,
                       "path": workspaces.relative_to(home).as_posix(), "errno": exc.errno})
        round_state.stamp = None
        round_state.workspaces = ()
        round_state.later_store.clear()


def _candidate_exists_checked(
    home: Path,
    path: Path,
    mode_key: tuple[bool, bool],
    errors: _StoreDiscoveryErrors,
) -> bool | None:
    from ..local_storage.maintenance import local_store_candidate_exists

    try:
        return local_store_candidate_exists(
            home,
            path,
            include_event_files=mode_key[0],
            include_segment_only_dirs=mode_key[1],
        )
    except OSError as exc:
        relative = path.relative_to(home)
        errors.append({"source": str(relative), "error_type": type(exc).__name__,
                       "path": relative.as_posix(), "errno": exc.errno})
        return None


def _workspace_relpath(name: str) -> str:
    return str(Path("workspace", "runtime", "workspaces", name, "local_store", "local.db"))


def _seek_workspace_indices(names: tuple[str, ...], after: str) -> tuple[tuple[int, ...], int]:
    ws_prefix = str(Path("workspace", "runtime", "workspaces")) + os.sep
    if not after or after < ws_prefix:
        return (), 0
    if not after.startswith(ws_prefix):
        return (), len(names)
    after_ws = after[len(ws_prefix):].split(os.sep, 1)[0]
    prefixes: list[int] = []
    for length in range(1, len(after_ws) + 1):
        prefix = after_ws[:length]
        pos = bisect_left(names, prefix)
        if pos < len(names) and names[pos] == prefix and _workspace_relpath(prefix) > after:
            prefixes.append(pos)
    return tuple(prefixes), bisect_right(names, after_ws)


def _iter_discovery_pass(
    home: Path,
    round_state: _StoreDiscoveryRound,
    after: str,
    mode_key: tuple[bool, bool],
    errors: _StoreDiscoveryErrors,
):
    for fixed_rel in _FIXED_STORE_CANDIDATES:
        rel = str(Path(fixed_rel))
        if not after or rel > after:
            path = home / fixed_rel
            if _candidate_exists_checked(home, path, mode_key, errors):
                yield path
    names = round_state.workspaces
    if not names:
        return
    prefix_indices, start_idx = _seek_workspace_indices(names, after)
    for idx in prefix_indices:
        path = home / _workspace_relpath(names[idx])
        if _candidate_exists_checked(home, path, mode_key, errors):
            yield path
    for idx in range(start_idx, len(names)):
        rel = _workspace_relpath(names[idx])
        if after and rel <= after:
            continue
        path = home / rel
        if _candidate_exists_checked(home, path, mode_key, errors):
            yield path


def _iter_discovery_candidates(
    home: Path,
    round_state: _StoreDiscoveryRound,
    after: str,
    mode_key: tuple[bool, bool],
    errors: _StoreDiscoveryErrors,
):
    yielded = False
    for item in _iter_discovery_pass(home, round_state, after, mode_key, errors):
        yielded = True
        yield item
    if after and not yielded:
        yield from _iter_discovery_pass(home, round_state, "", mode_key, errors)


def _iter_pending_candidates(
    home: Path,
    pending_refs: set[str],
    after: str,
    mode_key: tuple[bool, bool],
    errors: _StoreDiscoveryErrors,
    absent_pending: set[str],
):
    valid_paths: list[Path] = []
    for ref in pending_refs:
        if not isinstance(ref, str) or not ref:
            continue
        rel_path = Path(ref)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            absent_pending.add(ref)
            continue
        valid_paths.append(home / rel_path)
    ordered = sorted(dict.fromkeys(valid_paths))
    yielded = False
    for path in ordered:
        ref = str(path.relative_to(home))
        if not after or ref > after:
            exists = _candidate_exists_checked(home, path, mode_key, errors)
            if exists is True:
                yielded = True
                yield path
            elif exists is False:
                absent_pending.add(ref)
    if after and not yielded:
        for path in ordered:
            ref = str(path.relative_to(home))
            if ref <= after:
                exists = _candidate_exists_checked(home, path, mode_key, errors)
                if exists is True:
                    yield path
                elif exists is False:
                    absent_pending.add(ref)


def _later_discovery_store(page, after, known, errors):
    # W=2000/D=40 的顺向前探会跨两页重复探空档（2206 次）。末端真库只证明 more，不作为 seek 起点。
    state, mode = page.round_state, page.mode_key
    boundary = page.entries[-1].relative_to(page.home)
    hint = state.later_store.get(mode)
    if hint is not None and hint > boundary and str(hint) > after:
        path = page.home / hint
        if path == known or _candidate_exists_checked(page.home, path, mode, errors):
            return path

    workspaces = (_workspace_relpath(name) for name in reversed(state.workspaces))
    for name in chain(workspaces, reversed(_FIXED_STORE_CANDIDATES)):
        rel = Path(name)
        if rel <= boundary:
            break
        path = page.home / rel
        if rel != hint and str(rel) > after and _candidate_exists_checked(page.home, path, mode, errors):
            state.later_store[mode] = rel
            return path
    state.later_store.pop(mode, None)
    return None


def _extend_store_discovery_page(
    page: _StoreDiscoveryPage,
    paths: list[Path],
    errors: _StoreDiscoveryErrors,
    *,
    target_count: int,
) -> None:
    if not page.used_window:
        return
    state = page.round_state
    probe = state is not None and target_count == 1
    if probe:
        hint = state.later_store.get(page.mode_key)
        if hint is not None and _candidate_exists_checked(page.home, page.home / hint, page.mode_key, errors):
            paths[:] = [page.home / hint]
            return

    # entries 始终是页首的连续真库。页末额外一项即使远在后面也只供 more 判断；
    # 同拍扩页仍从原迭代器继续，下一拍总从持久 after 重新定位。
    known = paths[-1] if len(paths) > len(page.entries) else None
    count = target_count if state is None or probe else target_count - 1
    while not page.exhausted and len(page.entries) < count:
        path = next(page.stream, None)
        if path is None:
            page.exhausted = True
            page.close()
        else:
            page.entries.append(path)
    paths[:] = page.entries
    if state is None or page.exhausted:
        return
    if probe:
        state.later_store[page.mode_key] = page.entries[0].relative_to(page.home)
        return
    after = (page.cursor or {}).get("after", "")
    if str(page.entries[0].relative_to(page.home)) <= after:
        after = ""  # 没有大于旧续点的库时，与原全扫一样绕回第一页。
    later = _later_discovery_store(page, after, known, errors)
    if later is None:
        page.exhausted = True
        page.close()
    else:
        paths.append(later)


# LLM: 三个固定库名与workspace一层沿当前游标按页检查；pending阶段直接定位未完路径，轮次结束即丢弃有序候选。
# 函数用途: 共用LocalStore数据库与事件发现；默认不建库，事件恢复仍拒绝链接及特殊文件。
def _local_store_database_paths(
    home: Path, *, include_event_files: bool = False, include_segment_only_dirs: bool = False,
) -> tuple[list[Path], _StoreDiscoveryErrors]:
    home = Path(home)
    mode_key = (bool(include_event_files), bool(include_segment_only_dirs))
    errors: _StoreDiscoveryErrors = []
    window = _STORE_DISCOVERY_WINDOW.get()
    if window is None or window.home != home:
        round_state = _StoreDiscoveryRound()
        _ensure_round_workspaces(home, round_state, errors)
        result = list(_iter_discovery_pass(home, round_state, "", mode_key, errors))
        return result, errors

    window.used_window = True
    window.mode_key = mode_key
    cursor = window.cursor if isinstance(window.cursor, dict) else {}
    after = cursor.get("after", "") if isinstance(cursor.get("after", ""), str) else ""
    if cursor.get("mode") == "pending":
        window.round_state = None
        window.stream = _iter_pending_candidates(
            home,
            set(cursor.get("pending", ())),
            after,
            mode_key,
            errors,
            window.absent_pending,
        )
    else:
        window.round_state = _resolve_round_state(home, window.cursor, mode_key)
        _ensure_round_workspaces(home, window.round_state, errors)
        window.stream = _iter_discovery_candidates(home, window.round_state, after, mode_key, errors)

    paths: list[Path] = []
    _extend_store_discovery_page(window, paths, errors, target_count=window.max_count)
    if window.round_state is not None:
        if paths:
            window.round_state.active_modes.add(mode_key)
        else:
            _retire_discovery_mode(home, window.cursor, mode_key)
    return paths, errors


_FAILED_ACTION_STATES = frozenset({'failed', 'collision', 'state_changed'})


@dataclass(frozen=True)
class _LaneFailure:
    """只在本片内统一首错，旧版仍读取原来的各域回执。"""

    error_type: str
    error: str


def _lane_failure(first, lane, errors):
    # 已校验的存储回执必有 code。线程和子代理有 message，索引与归档有 reason，其余至多附相对路径。
    if errors and lane not in first:
        item = errors[0]
        code = item['code']
        if lane in ('thread_index', 'subagents'):
            text = item.get('message', item.get('path', code))
        elif lane == 'task_call_telemetry':
            text = item.get('reason', item.get('record_code', code))
        elif lane in ('global_indexes', 'runtime_history'):
            text = item.get('reason', code)
        else:
            text = item.get('path', code)
        first[lane] = _LaneFailure(item.get('error_type', code), text)


def _retention_failures(retention, fields):
    first = {}
    errors = retention.isolated_errors or (retention.errors if fields['apply_outcome'] == 'refused' else ())
    if errors:
        first['owner_retention'] = _LaneFailure(errors[0].error_code, errors[0].message)
    if fields['failed_action_count']:
        by_path = {}
        for error in retention.errors:
            by_path.setdefault(error.path, error)
        for action in retention.actions:
            if action.status in _FAILED_ACTION_STATES and action.category not in first:
                error = by_path.get(str(action.path))
                first[action.category] = (_LaneFailure(error.error_code, error.message) if error
                                          else _LaneFailure(action.status, action.reason))
    return first


def _publish_with_failures(path, payload, expected, current, first, effects):
    from ..contracts.diagnostics import redact_diagnostic_text

    for name, lane in (('local_store_events_maintenance', 'local_events'),
                       ('derived_records_pruned', 'derived_records_pruned')):
        if name not in effects:
            continue
        report = effects[name]
        if report.get('discovery_errors'):
            item = report['discovery_errors'][0]
            first.setdefault(lane, _LaneFailure(item['error_type'], item['path']))
            continue
        for store in report.get('stores', (report,)):
            if lane in first:
                break
            if lane == 'local_events' and store.get('errors'):
                _lane_failure(first, lane, store['errors'])
            elif 'error_type' in store:
                text = store['reason'] if lane == 'local_events' else (
                    store['error_message'] if 'error_message' in store else store['reason_code'])
                first[lane] = _LaneFailure(store['error_type'], text)
    for lane, field in (('run_closeout_backfill', 'reason'), ('asset_usage', 'reason'),
                        ('local_store_fts_upgrade', 'status')):
        report = effects.get(lane, {})
        if 'error_type' in report:
            first[lane] = _LaneFailure(report['error_type'], report[field])
    if codes := effects.get('candidate_node_continuation', {}).get('errors'):
        first['candidate_node_continuation'] = _LaneFailure(codes[0], codes[0])

    # 只留本户当天已报的通道名。沿用维护写者和代次围栏，续页不重放旧回执。
    day = int(current // DAY_SECONDS)
    prior = payload.get('reported_failures', {})
    seen = set(prior['lanes']) if prior.get('day') == day else set()
    new = first.keys() - seen
    if new:
        payload['reported_failures'] = {'day': day, 'lanes': sorted(seen | new)}
    _publish_marker(path, payload, expected)
    for lane in sorted(new):
        failure = first[lane]
        line = f'OWNER_MAINTENANCE_ERROR lane={lane} error_type={failure.error_type} error={failure.error}'
        _logger.warning('%s', ' '.join(redact_diagnostic_text(line).split())[:300])


# LLM: caller已持原maintenance锁；仍写原唯一schema/状态口径，不把局部成功变成新许可或第二账。
# 函数用途: 用原保留回执和附加维护事实更新同一个maintenance.json。
# LLM: R1先核header，未知扩展保真；partial只由已确认的领域回执派生，不能被日周期吞掉。
# 函数用途: 在原状态写者内保存扩展、来源游标及下一拍责任。
def _write_maintenance_result(state_path, retention, previous, current, effects, *, config=None, first_errors=None):
    from .home_retention import maintenance_fence, require_maintenance_fence
    from .owner_quota import refresh_owner_quota_host_rows

    require_schema_generation(previous)
    expected = maintenance_fence(previous)
    canonical = _maintenance_marker(state_path, context='owner_maintenance.fence')
    require_maintenance_fence(canonical, expected)
    fields = _outcome_fields(retention, previous, current)
    decision_epoch = expected[1] + 1
    payload = {**previous, "schema_generation": 1, "maintenance_epoch": decision_epoch,
               "retention_decision_epoch": decision_epoch,
               "schema_version": "owner-maintenance.v1", "last_attempt_at": current, **fields,
               "load_errors": list(retention.load_errors), "legal_hold": retention.legal_hold, **effects}
    if isinstance(effects.get('storage_maintenance'), dict):
        storage = effects['storage_maintenance']
        payload['maintenance_partial'] = storage.get('continuation_pending', storage['partial'])
        payload['storage_maintenance'] = {**storage, 'maintenance_epoch': expected[1] + 1}
    if any(effects.get(key, {}).get('partial') is True for key in
           ('derived_records_pruned', 'local_store_events_maintenance', 'daily_archive_locks',
            'run_workspace_locks')):
        payload['maintenance_partial'] = True
    if getattr(retention, 'scan_partial', False) is True:
        payload['maintenance_partial'] = True
    payload['retention_scan_partial'] = bool(getattr(retention, 'scan_partial', False))
    payload['retention_policy_fingerprint'] = getattr(retention, 'policy_fingerprint', '')
    payload.pop('candidate_node_continuation', None)
    _record_pin_pacing(retention, payload, previous, config)
    _record_partial_progress(retention, payload, previous, current)
    _record_daily_review(state_path.parent.parent, payload)
    first = _retention_failures(retention, fields)
    for lane, error in (first_errors or {}).items():
        first.setdefault(lane, error)
    _publish_with_failures(state_path, payload, expected, current, first, effects)
    _maybe_release_owner_pins(state_path.parent.parent, payload)
    # 维护状态在配额准入外写入；写完按当前内容核过data与root目录行并采纳新目录戳（锁忙或核验不过即留给准入核验）。
    refresh_owner_quota_host_rows(state_path.parent.parent, ('data', ''))
    return OwnerMaintenanceResult(True, fields["status"], retention, apply_outcome=fields["apply_outcome"],
        isolated_error_count=fields["isolated_error_count"], failed_action_count=fields["failed_action_count"],
        epoch=decision_epoch, reasons=_refusal_reasons(fields["apply_outcome"], retention.load_errors),
        target=str(state_path.parent.parent))


_PIN_READING_LANES = frozenset({
    "tool_outputs",
    "subagents",
    "asset_auxiliary",
    "session_task_payloads",
})


def _maybe_release_owner_pins(owner_root: Path, marker: dict[str, Any]) -> None:
    from ..memory_store.retention_scan import (
        release_owner_pin_builds,
        set_owner_local_store_round,
    )

    pacing = marker.get("retention_pin_pacing")
    pin_held = (
        isinstance(pacing, dict)
        and pacing.get("pin_only") is True
        and type(pacing.get("retries")) is int
        and pacing["retries"] > 0
    )
    if (
        marker.get("maintenance_partial") is not True
        or marker.get("apply_outcome") in ("refused", "legal_hold")
        or marker.get("maintenance_partial_stalled") is True
        or pin_held
    ):
        release_owner_pin_builds(owner_root)
        return
    derived = marker.get("derived_records_pruned")
    events = marker.get("local_store_events_maintenance")
    derived_discovering = (
        isinstance(derived, dict)
        and derived.get("partial") is True
        and isinstance(derived.get("cursor"), dict)
        and derived["cursor"].get("mode") != "pending"
    )
    events_discovering = (
        isinstance(events, dict)
        and events.get("partial") is True
        and isinstance(events.get("cursor"), dict)
        and events["cursor"].get("mode") != "pending"
    )
    if not derived_discovering and not events_discovering:
        set_owner_local_store_round(owner_root, None)
    storage = marker.get("storage_maintenance")
    pending_kinds = storage.get("pending_kinds") if isinstance(storage, dict) else None
    pin_needed = (
        marker.get("retention_scan_partial") is True
        or (isinstance(derived, dict) and derived.get("partial") is True)
        or bool(set(pending_kinds or ()) & _PIN_READING_LANES)
    )
    if not pin_needed:
        release_owner_pin_builds(owner_root)


# LLM: 只取结构化 error_code 与 path（兼容对象与 maintenance.json 回读的 dict），不含正文；非 refused 返回空。
# 函数用途: 把整份拒绝的加载错误压成有界的「错误码@路径」列表，供 Gateway 按 epoch 记录拒绝原因。
def _refusal_reasons(apply_outcome: str, errors) -> tuple[str, ...]:
    if apply_outcome != "refused":
        return ()
    policy_reasons, other_reasons = [], []
    for error in errors or ():
        if isinstance(error, dict):
            code, path = error.get("error_code"), error.get("path")
        else:
            code, path = getattr(error, "error_code", None), getattr(error, "path", None)
        if not isinstance(code, str) or not code:
            continue
        reasons = policy_reasons if code in _POLICY_LEVEL_ERROR_CODES | {"MEMORY_RETENTION_POLICY_MISSING"} else other_reasons
        item = f"{code}@{path or ''}"
        if item not in reasons and len(reasons) < _REFUSAL_REASONS_MAX_COUNT:
            reasons.append(item)
        if len(policy_reasons) == _REFUSAL_REASONS_MAX_COUNT:
            break
    return tuple((policy_reasons + other_reasons)[:_REFUSAL_REASONS_MAX_COUNT]) or (
        "RETENTION_NOT_APPLIED_WITHOUT_STRUCTURED_REASON@",
    )


# LLM: 维护状态里描述「这轮结果」的字段只在这里算：旧口径 status / last_success_at 含义不变；新增的 apply_outcome /
#   isolated_error_count / last_applied_at 说清执行事实（被拒或法律保留时 last_applied_at 沿用上次，旧文件按 0）。
#   从 run_owner_retention_if_due 抽出只为控制函数长度，纯计算、不做 IO。
# 函数用途: 由保留回执、上一次维护状态和本轮时刻算出状态、动作计数与执行结果字段。
def _outcome_fields(retention: OwnerRetentionPlan, previous: dict[str, Any], current: float) -> dict[str, Any]:
    status = _maintenance_status(retention)
    outcome = _apply_outcome(retention)
    return {
        "status": status,
        "last_success_at": current if status == "success" else _timestamp(previous.get("last_success_at")),
        "action_count": len(retention.actions),
        "failed_action_count": sum(
            action.status in _FAILED_ACTION_STATES for action in retention.actions
        ),
        # status 有路径级错误就记 policy_unavailable，会把"其实执行了"掩盖掉；下面三个键说清执行事实。
        "apply_outcome": outcome,
        "isolated_error_count": len(retention.isolated_errors),
        "last_applied_at": current if outcome == "applied" else _timestamp(previous.get("last_applied_at")),
    }


#   回收只读 active 记忆算出保留集合，不加载嵌入模型、不联网；失败只记 0，绝不影响保留策略结果。
#   路径必须用 canonical 字段（owner_memory_long_term_jsonl），此前手拼 `memory/memory.jsonl` 在生产布局下
#   文件根本不存在，于是每天写一个假的 `text_vector_cache_reclaimed: 0`——看起来像"跑过、没有孤儿"。
# 函数用途: 在 owner 维护里回收正文哈希缓存中不属于任何 active 记忆的键。
def _reclaim_text_vector_cache_orphans(home: MyAgentHomePaths) -> tuple[int, str]:
    """返回 (回收数, 错误码)。错误码为空表示这次真的跑过；非空表示"0 不是因为没孤儿"。"""
    try:
        from ..memory_store.jsonl import JsonlMemory
        from .owner_quota import owner_quota_enforcer_from_policy

        memory_path = home.owner_memory_long_term_jsonl
        if not memory_path.exists():
            return 0, "memory_file_missing"
        quota = owner_quota_enforcer_from_policy(home.owner_home_dir)

        memory = JsonlMemory(memory_path, quota_enforcer=quota)
        # 普通维护已持状态锁，必须让竞争中的 quota→JSON 持有人先走。
        return memory.reclaim_text_cache_orphans(
            quota_blocking=False,
        )
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception as exc:
        # 建缓存/读记忆失败也返回 0，但与"确实没有孤儿"必须分得开——否则又是一条假的结构化事实。
        return 0, f"{type(exc).__name__}: {exc}"


# LLM: 原callback逐chmod重核scope；四类实际未知透传，默认路径原统计/故障语义不变。
#   收紧动作本身不做 IO 之外的判断；memory_archive 不存在时返回全零（还没建归档属正常）。
#   导入或整体失败只记 error 字符串，维护状态照写，绝不让归档收紧拖垮 retention 主流程。
# 函数用途: 收紧本 owner memory_archive 目录树的权限，返回可直接写进维护状态的结构化事实。
def _tighten_archive_permissions(home: MyAgentHomePaths) -> dict[str, Any]:
    try:
        from ..memory_archive.storage import tighten_memory_archive_permissions

        archive = Path(home.owner_home_dir) / "memory_archive"
        return tighten_memory_archive_permissions(archive)
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


# LLM: 旧汇总口径，含义保持不变（持久化字段只加不改）：只要有任何错误（含已被隔离的路径级错误）就是 policy_unavailable。
#   判断是否真的执行过用 _apply_outcome，不要改这里。
# 函数用途: 给出维护状态文件里的旧 status 值。
def _retention_policy_missing(retention):
    return any(
        (error.get("error_code") if isinstance(error, dict) else getattr(error, "error_code", None))
        == "MEMORY_RETENTION_POLICY_MISSING"
        for error in retention.load_errors
    )


def _maintenance_status(retention: OwnerRetentionPlan) -> str:
    if retention.legal_hold:
        return "legal_hold"
    if _retention_policy_missing(retention):
        return "policy_missing"
    if retention.load_errors:
        return "policy_unavailable"
    if any(action.status in {"failed", "collision"} for action in retention.actions):
        return "partial_failure"
    return "success"


# LLM: 只看 report.applied 与 legal_hold，不看错误列表：有路径级错误但执行了其余动作仍是 applied；
#   refused 与 retention.apply() 的整份拒绝是同一个判定（_has_policy_level_error，即 _POLICY_LEVEL_ERROR_CODES：
#   策略无效/读不了、候选账本读不了），这里不另造错误码集合。
# 函数用途: 给出本轮保留到底执行了没有：applied / refused / legal_hold。
def _apply_outcome(retention: OwnerRetentionPlan) -> str:
    if retention.legal_hold:
        return "legal_hold"
    return "applied" if retention.applied else "refused"


# LLM: 删除闸门与 retention.apply() 的整份拒绝同口径：只有带结构化 error_code 与非空 path、且不属于策略级的
#   错误，才算已被保留计划隔离到单一路径；引用源不完整、裸字符串、缺字段、策略级码一律视为不安全。
# 函数用途: 判断保留加载错误是否全部为已隔离的路径级错误（兼容对象与 maintenance.json 回读的 dict）。
def _retention_errors_path_scoped(errors) -> bool:
    for error in errors or ():
        if isinstance(error, dict):
            code, path = error.get("error_code"), error.get("path")
        else:
            code, path = getattr(error, "error_code", None), getattr(error, "path", None)
        if type(code) is not str or not code or not path or code in _POLICY_LEVEL_ERROR_CODES | {"MEMORY_RETENTION_PIN_SOURCE_UNREADABLE", "MEMORY_RETENTION_POLICY_MISSING"}:
            return False
    return True


# 函数用途: 派生记录、工作流与存储通道等删除类维护共用的安全闸门。
def _retention_deletion_safe(retention) -> bool:
    return (bool(retention.applied) and not retention.legal_hold
            and not getattr(retention, "scan_partial", False)
            and _retention_errors_path_scoped(retention.load_errors))


# 保留策略文件自身的错误：策略缺失、无效或读不了时，连 legal hold 都不可知。
_POLICY_FILE_ERROR_CODES = _POLICY_LEVEL_ERROR_CODES - {"MEMORY_RETENTION_CANDIDATES_UNREADABLE"}


# 函数用途: 基础 Home 的默认身份元数据可为空；只按原解析器的精确 local/main 路径补齐，显式冲突仍由身份检查拒绝。
def _default_identity_home(home):
    if isinstance(home, MyAgentHomePaths) and not home.owner_id:
        from .owner_resolver import home_paths_with_owner, resolve_owner_home

        default_owner = resolve_owner_home(home.root)
        if home.owner_home_dir == default_owner.home_dir:
            return home_paths_with_owner(home, default_owner)
    return home


# 函数用途: home 的 owner 身份是否规范且与其目录一致（local/<名> 或 providers/<p>/users|groups/<id>）。
def _canonical_owner_home(home) -> bool:
    owner_id = getattr(home, 'owner_id', '')
    parts = Path(owner_id).parts
    valid_identity = ((len(parts) == 2 and parts[0] == 'local')
                      or (len(parts) == 4 and parts[0] == 'providers' and parts[2] in ('users', 'groups')))
    return bool(valid_identity and owner_id and Path(home.owner_home_dir) == Path(home.root) / 'owners' / owner_id
                and '..' not in Path(owner_id).parts and not Path(owner_id).is_absolute())


# 不读引用的通道由本库事实证明可删，
#   所以不受 pin 覆盖未完成（scan_partial）、路径级错误或候选账本错误的连坐；只要求 legal hold 已知为否。
#   全局证明不完整时，策略中只要有按任务的法律保留，就不放行这些通道。
#   并要求 home 的 owner 身份规范——它读的是该 home 下的策略，身份对不上就不知道读的是谁的策略。
# 函数用途: 判断"本库自证"通道在全局闸门不放行时，这一拍能否删除。
def _own_store_deletion_safe(retention, home) -> bool:
    from ..memory_store.retention_scan import _load_policy

    # 日维护与 transition 传入的是未补齐身份的基础 Home；与存储维护片同一补齐规则后再检查。
    if retention.legal_hold or not _canonical_owner_home(_default_identity_home(home)):
        return False
    for error in retention.load_errors or ():
        code = error.get("error_code") if isinstance(error, dict) else getattr(error, "error_code", None)
        if code in _POLICY_FILE_ERROR_CODES:
            return False
    policy, error = _load_policy(Path(home.owner_retention_json))
    return (error is None and policy is not None and policy.maintenance_enabled and policy.maintenance_interval_seconds > 0
            and not policy.legal_hold and not policy.legal_hold_task_ids)


# 函数用途: 按通道声明的依赖选择删除闸门：全局闸门放行时照旧；不放行时只有"本库自证"通道看自己的闸门。
def _lane_deletion_safe(kind: str, retention, home) -> bool:
    if _retention_deletion_safe(retention):
        return True
    return kind not in _PIN_READING_LANES and _own_store_deletion_safe(retention, home)


# LLM: 所有普通与transition维护写者共用此路径，不能另建epoch账本。
# 函数用途: 返回owner维护唯一状态文件位置。
def _maintenance_state_path(owner_home: Path) -> Path:
    return owner_home / "data" / "maintenance.json"


# LLM: 原callback覆盖repo构造与逐条rcb写；候选扫描门外，四类实际未知不降级或写假迁移完成。
#   rcb 迁移的维护侧入口：只接 owner home，自己定位 runtime.db（延迟导入 runtime_db，
#   保持本模块加载面不变）；无库、库坏或迁移失败都返回结构化回执（error_type），
#   绝不让迁移拖垮 retention 主流程。
# 函数用途: 在 owner 维护里对当前 owner 的 runtime.db 执行一次历史悬挂补收口迁移。
def _backfill_hung_runs(home: MyAgentHomePaths, *, now: float) -> dict[str, Any]:
    try:
        from ..runtime_db.repository import RuntimeRepository
        from ..runtime_db.run_closeout_backfill import apply_run_closeout_backfill
        from ..runtime_db.schema import runtime_db_path

        db_path = runtime_db_path(Path(home.owner_home_dir))
        if not db_path.exists():
            return {"executed": False, "reason": "no_runtime_db"}
        return apply_run_closeout_backfill(RuntimeRepository(db_path), now=now)
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception as exc:  # noqa: BLE001 迁移失败不反噬保留主流程
        return {"executed": False, "reason": "error", "error_type": type(exc).__name__}


def _run_owner_event_slice(home, *, now, config, cursor):
    from ..io.sqlite_scope import sqlite_connection_scope
    from ..local_storage.events import event_maintenance_slice

    slice_ms = getattr(config, 'retention_scan_slice_ms', _OWNER_LANE_SLICE_MS)
    with event_maintenance_slice(time.monotonic() + slice_ms / 1000), sqlite_connection_scope(enabled=True):
        return _maintain_local_store_events(home, now=now, cursor=cursor, config=config)


def _maintain_local_store_event_page(home, *, now, cursor, config):
    with _drop_interrupted_store_round(home.owner_home_dir):
        from ..local_storage.events import event_maintenance_deadline, event_maintenance_expired
        from ..local_storage.maintenance import (
            build_local_events_policy_gate,
            local_events_deletion_veto,
        )
        from ..memory_store.retention_scan import _load_policy

        idle = _event_idle_check() if event_maintenance_deadline() is not None else None
        # 双轨审查 D-P1-1：日维护、transition 与配额续作都走这里；按执行时现读的策略否决（含按任务 hold）。
        policy_path = Path(home.owner_retention_json)
        policy, policy_error = _load_policy(policy_path)
        veto = local_events_deletion_veto(policy, policy_error)
        if veto is not None:
            if cursor is not None:
                return {"executed": False, "reason": veto, "partial": True, "cursor": deepcopy(cursor)}
            return {"executed": False, "reason": veto}
        age_before = (now - timedelta(days=policy.audit_days).total_seconds()
                      if policy is not None and policy_error is None and policy.maintenance_enabled
                      and policy.audit_days > 0 else None)
        with _store_discovery_page(home.owner_home_dir, cursor, limit=8) as page_state:
            databases, discovery_errors = _local_store_database_paths(
                home.owner_home_dir, include_event_files=True, include_segment_only_dirs=True,
            )
            if not databases:
                if discovery_errors:
                    report = {"executed": False, "reason": "error", "counts_complete": False,
                              "error_type": discovery_errors[0]["error_type"], "discovery_errors": discovery_errors}
                    if cursor is not None:
                        report.update(partial=True, cursor=_preserve_store_cursor(home.owner_home_dir, cursor, page_state))
                    return report
                return {"executed": False, "reason": "no_local_store"}
            selected, position = _maintenance_store_page(databases, home.owner_home_dir, cursor)
        policy_gate = build_local_events_policy_gate(policy_path, now=now, age_before=age_before)
        segment_cursors = (
            dict(cursor.get("segment_cursors"))
            if isinstance(cursor, dict) and isinstance(cursor.get("segment_cursors"), dict)
            else {}
        )
        results = []
        counter_keys = (
            "selected", "deleted_db", "deleted_jsonl", "removed_segments", "removed_bytes",
            "expired_by_age", "quarantined_segments", "failed_segments", "scanned_bytes", "rotated_segments",
        )
        for index, path in enumerate(selected):
            ref = str(path.relative_to(home.owner_home_dir))
            if event_maintenance_expired():
                item = {"executed": False, "ok": True, "reason": "budget_exhausted", "partial": True,
                        "segment_cursor": segment_cursors.get(ref)}
            else:
                item = _maintain_event_store(
                    path.parent, now=now, db_path=path, idle=idle,
                    age_before=age_before, policy_gate=policy_gate, segment_cursor=segment_cursors.get(ref), config=config,
                )
            if item.get("vetoed") is True:
                veto_cursor = item.pop("segment_cursor", None)
                pending = set(position.get("pending", ()))
                for done_path, done_res in zip(selected[:index], results, strict=True):
                    done_ref = str(done_path.relative_to(home.owner_home_dir))
                    if done_res.get("partial") is True:
                        pending.add(done_ref)
                    else:
                        pending.discard(done_ref)
                for remain_path in selected[index:]:
                    pending.add(str(remain_path.relative_to(home.owner_home_dir)))
                if isinstance(veto_cursor, dict) and veto_cursor:
                    segment_cursors[ref] = veto_cursor
                more = position.pop("more")
                if not more:
                    _retire_discovery_mode(home.owner_home_dir, position, (True, True))
                    position.update(after="", mode="pending")
                position["pending"] = sorted(pending)
                position.pop("_resuming", None)
                active_cursors = {key: value for key, value in segment_cursors.items() if key in pending}
                if active_cursors:
                    position["segment_cursors"] = active_cursors
                else:
                    position.pop("segment_cursors", None)
                prior_and_current = [*results, item]
                summary = {
                    "executed": False,
                    "reason": item["reason"],
                    "partial": True,
                    "cursor": position,
                    **{key: sum(entry.get(key, 0) for entry in prior_and_current) for key in counter_keys},
                }
                if discovery_errors:
                    summary.update(counts_complete=False, discovery_errors=discovery_errors)
                return summary
            seg_cursor = item.pop("segment_cursor", None)
            if item.get("partial") is True and isinstance(seg_cursor, dict) and seg_cursor:
                segment_cursors[ref] = seg_cursor
            else:
                segment_cursors.pop(ref, None)
            results.append(item)
        if len(results) == 1:
            summary = results[0]
        else:
            summary = {"executed": any(result["executed"] for result in results),
                       "ok": all(result.get("ok", False) for result in results),
                       "counts_complete": all(result.get("ok", False) for result in results),
                       "side_effects_unknown": any(result.get("side_effects_unknown", False) for result in results),
                       **{key: sum(result.get(key, 0) for result in results) for key in counter_keys},
                       "stores": [{"directory": str(path.parent.relative_to(home.owner_home_dir)),
                                   "database": str(path.relative_to(home.owner_home_dir)), **result}
                                  for path, result in zip(selected, results, strict=True)]}
        pos_update = _maintenance_store_position(selected, home.owner_home_dir, results, position)
        if isinstance(pos_update.get("cursor"), dict):
            pending_set = set(pos_update["cursor"].get("pending", ()))
            active_cursors = {key: value for key, value in segment_cursors.items() if key in pending_set}
            if active_cursors:
                pos_update["cursor"]["segment_cursors"] = active_cursors
            else:
                pos_update["cursor"].pop("segment_cursors", None)
        summary.update(pos_update)
        if discovery_errors:
            summary = {**summary, "ok": False, "counts_complete": False, "discovery_errors": discovery_errors}
        return summary


# LLM: 共用本owner单次候选发现，不再重复扫描同一workspace/DB；保留JSONL-only恢复，逐库共用当拍剩余时间，四类未知原抛。
#   Q-15：普通（非协调者）路径为每次破坏性提交挂上只读策略小 JSON 的写门，被否决立即停止并保留可续游标；
#   Q-22：每个无库事件目录的下一候选与段内进度持久化在 maintenance.json 的 cursor.segment_cursors。
#   executed=False表示没有完整返回成功，非未写入证明；异常后的副作用未知及不完整计数须单列。
#   Home当前没有owner_local_store_dir字段，真实默认库由runtime_paths放在workspace/runtime/workspaces/*/local_store。
# 函数用途: 在原owner后台周期裁剪既有事件库，把执行或跳过事实交给同一maintenance.json。
def _maintain_local_store_events(home: MyAgentHomePaths, *, now: float, cursor=None, config=None) -> dict[str, Any]:
    try:
        return _maintain_local_store_event_page(home, now=now, cursor=cursor, config=config)
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception as exc:
        return {"executed": False, "reason": "error", "error_type": type(exc).__name__}


#   普通异常可能发生在SQL提交后，不能将未完成冒充零副作用，也不根据缺失阶段结果推算删除数。
# 函数用途: 对原库精确文件名推进一批维护，兼容目录旧调用，不误建legacy库的local.db。
def _maintain_event_store(
    directory: Path, *, now: float, db_path: Path | None = None, idle=None,
    age_before: float | None = None, policy_gate=None, segment_cursor: dict | None = None, config=None,
) -> dict[str, Any]:
    from ..local_storage.event_segment_proofs import (
        LocalEventsDeletionVetoed,
        expire_legacy_event_segments_without_db,
    )

    try:

        from ..local_storage import LocalStore
        from ..local_storage.events import event_segments_dir, maintain_due_event_rotation
        from ..local_storage.maintenance import (
            STEADY_STATE_EVENTS_KEEP_LAST,
            STEADY_STATE_EVENTS_MAX_DELETE,
        )
        from .storage_lanes import STORAGE_LANE_SLICE_BYTES

        target_db = db_path or directory / "local.db"
        event_path = directory / "events.jsonl"
        segment_dir = event_segments_dir(event_path)
        if target_db.is_symlink() or event_path.is_symlink() or segment_dir.is_symlink():
            return {"executed": False, "reason": "unsafe_event_store_path", "counts_complete": False}
        if not target_db.exists() and not event_path.exists():
            # 只有封存段的旧工作区没有 SQL 事实，不能用 LocalStore 构造一份空库。
            progress = expire_legacy_event_segments_without_db(
                segment_dir, age_before=age_before, max_bytes=STORAGE_LANE_SLICE_BYTES,
                write=policy_gate, cursor=segment_cursor,
            )
            return {
                "executed": True, "ok": progress["ok"], "selected": 0, "deleted_db": 0,
                "deleted_jsonl": progress["removed_segments"], "partial": not progress["complete"],
                "segment_cursor": progress["cursor"], **progress,
            }

        store = LocalStore(target_db)
        rotated = maintain_due_event_rotation(event_path, config=config, now=now,
                                              identity=store._events_db_identity, commit_gate=policy_gate)
        steps = []
        commit_gate = policy_gate

        # LLM: 保留原维护钩子，按量及按龄都消耗同一个有界底层步骤。
        # 函数用途: 把当次严格策略的按龄截止值与提交前策略写门传给事件裁剪步骤。
        def bounded(*, before=None, dry_run=False, keep_last=STEADY_STATE_EVENTS_KEEP_LAST,
                    max_delete=STEADY_STATE_EVENTS_MAX_DELETE):
            if dry_run:
                return preview(before=before, dry_run=True, keep_last=keep_last, max_delete=max_delete)
            report = store.prune_events_step(
                before=before, keep_last=keep_last, max_delete=max_delete,
                max_bytes=STORAGE_LANE_SLICE_BYTES, age_before=age_before,
                commit_gate=commit_gate, idle=idle,
            )
            steps.append(report)
            return report

        preview = store.prune_events_steady_state
        store.prune_events_steady_state = bounded
        result = store.maintain_events(max_batches=1, before=now)
        if rotated is not None:
            result["rotated_segments"] = 1
        if steps:
            result.update(steps[-1])
            # 删满上限说明可能还有积压，交由原分页 pending 机制续作。
            if int(steps[-1].get("selected") or 0) >= STEADY_STATE_EVENTS_MAX_DELETE:
                result["partial"] = True
        return {"executed": True, **result}
    except LocalEventsDeletionVetoed as veto:
        return {
            "executed": False,
            "vetoed": True,
            "reason": veto.reason,
            "partial": True,
            **({"segment_cursor": veto.cursor} if isinstance(veto.cursor, dict) and veto.cursor else {}),
            **(veto.progress or {}),
        }
    except BlockingIOError:
        return {"executed": False, "reason": "busy", "partial": True, "segment_cursor": segment_cursor}
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except sqlite3.Error as exc:
        from ..io.sqlite_connection import sqlite_error_details
        from ..local_storage.events import event_maintenance_deadline

        details = sqlite_error_details(exc)
        if event_maintenance_deadline() is not None and details.get("category") in {"busy", "locked"}:
            return {"executed": False, "ok": True, "reason": "event_store_sqlite_busy", "partial": True,
                    "segment_cursor": segment_cursor, "sqlite_primary_code": details["sqlite_primary_code"]}
        return {"executed": False, "reason": "error", "error_type": type(exc).__name__,
                "side_effects_unknown": True, "counts_complete": False}
    except Exception as exc:
        return {"executed": False, "reason": "error", "error_type": type(exc).__name__,
                "side_effects_unknown": True, "counts_complete": False}


# LLM: 无效间隔沿原每日默认，0仍表示禁用维护；不改变原配置口径。
# 函数用途: 解析非负维护间隔。
def _positive_interval(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return _DEFAULT_INTERVAL_SECONDS
    return max(0, parsed)


# LLM: 历史缺失或非法时间按0，仅用于到期判断，不授予清理权限。
# 函数用途: 读取兼容旧状态的非负时间戳。
def _timestamp(value: object) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "OwnerMaintenanceResult",
    "owner_maintenance_due",
    "owner_maintenance_target",
    "owner_retention_maintenance_at",
    "run_owner_retention_if_due",
    "owner_lock_sidecar_dirs",
    "reclaim_owner_orphan_lock_files",
    "maybe_run_cli_owner_maintenance",
]


# LLM: 本函数只编排原领域已提交回执，不创建删除权威；调用方仍走原request/owner/transition并写同一maintenance.json。
# 函数用途: 按item、字节、时间预算推进登记类别，未接线与未知结果保留为partial。
def run_storage_maintenance_slice(previous: dict, adapters: dict, *, max_items: int = 512,
                                  max_bytes: int = 8 * 1024 * 1024, max_seconds: float = 0.05,
                                  should_yield=None, read_fence=None, order: tuple[str, ...] | None = None) -> dict:
    import math

    from ..observability import health_metrics
    from .home_retention import maintenance_fence, require_maintenance_fence, storage_kind_registry

    require_schema_generation(previous)
    expected_fence = maintenance_fence(previous)
    if read_fence is not None:
        require_maintenance_fence(read_fence(), expected_fence)
    kinds = {kind.kind: kind for kind in storage_kind_registry()}
    if any(key not in kinds for key in adapters):
        raise ValueError('unknown_storage_kind')
    if order is not None and (not isinstance(order, tuple) or len(order) != len(kinds)
            or any(not isinstance(key, str) for key in order) or set(order) != set(kinds)):
        raise ValueError('invalid_maintenance_order')
    if (type(max_items) is not int or type(max_bytes) is not int
            or max_items < 0 or max_bytes < 0
            or type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or max_seconds < 0):
        raise ValueError('invalid_maintenance_budget')
    state = deepcopy(previous)
    cursors = state.setdefault('cursors', {})
    errors, completed = [], []
    missing = [key for key in kinds if not callable(adapters.get(key))]
    saved_pending = state.get('pending_kinds')
    if saved_pending is not None and (not isinstance(saved_pending, list)
            or any(key not in kinds for key in saved_pending)):
        raise ValueError('invalid_maintenance_pending_kinds')
    pending = set(saved_pending if saved_pending is not None else adapters) & set(adapters)
    items, size = 0, 0
    deadline = time.monotonic() + max_seconds if max_seconds else None
    partial = False
    ordered = tuple(kinds)
    next_kind = state.get('next_kind', ordered[0])
    if next_kind not in kinds:
        raise ValueError('invalid_maintenance_kind_cursor')
    start = ordered.index(next_kind)
    if order is not None:
        ordered = order
        start = ordered.index(next_kind) if previous.get("errors") and next_kind in ordered else 0
    for offset in range(len(ordered)):
        index = (start + offset) % len(ordered)
        key = ordered[index]
        adapter = adapters.get(key)
        if not callable(adapter) or key not in pending:
            continue
        if ((max_items and items >= max_items) or (max_bytes and size >= max_bytes)
                or (deadline is not None and time.monotonic() >= deadline)
                or (should_yield is not None and should_yield())):
            partial = True
            next_kind = key
            break
        budget = {'items': max_items - items if max_items else None,
                  'bytes': max_bytes - size if max_bytes else None, 'deadline': deadline}
        next_kind = ordered[(index + 1) % len(ordered)]
        try:
            # 围栏在开头和每个通道收尾时核；上一次核完到这里什么也没做，不再核一遍。
            receipt = adapter(deepcopy(cursors.get(key, {})), budget)
            if (not isinstance(receipt, dict) or not isinstance(receipt.get('cursor'), dict)
                    or type(receipt.get('complete')) is not bool
                    or any(type(receipt.get(field)) is not int or receipt[field] < 0 for field in ('items', 'bytes'))):
                raise ValueError('invalid_storage_maintenance_receipt')
            # 领域已确认提交后才发布来源位置；若返回前失败，旧游标仍承担恢复责任。
            if read_fence is not None:
                require_maintenance_fence(read_fence(), expected_fence)
            # S0-5：游标是否前进、是否完成一轮进入进程内维护健康账（只计量）。
            health_metrics.MAINTENANCE.record_run(key, advanced=receipt['cursor'] != cursors.get(key, {}),
                                                  complete=receipt['complete'])
            cursors[key] = deepcopy(receipt['cursor'])
            items += receipt['items']
            size += receipt['bytes']
            if receipt['complete']:
                completed.append(key)
                pending.discard(key)
            else:
                partial = True
        except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
            raise
        except Exception as exc:
            code = getattr(exc, 'code', '')
            if isinstance(exc, ValueError) and exc.args == ('MAINTENANCE_FENCE_CONFLICT',):
                code = 'MAINTENANCE_FENCE_CONFLICT'
            health_metrics.MAINTENANCE.record_error(key, code or type(exc).__name__)
            from ..contracts.diagnostics import redact_diagnostic_text

            errors.append({'kind': key, 'error_type': type(exc).__name__, 'error_code': code,
                           'error_message': redact_diagnostic_text(str(exc))[:1024],
                           'next_action': '核对该通道原始来源与游标后续扫；副作用未知时禁止原样盲重放。',
                           'side_effects_unknown': True})
            partial = True
            # 失败前可能已消耗额度；未知效果不能视为零并重新分给后续类别。
            break
    state.update({'schema_generation': 1, 'partial': partial or bool(pending) or bool(errors) or bool(missing),
                  'items': items, 'bytes': size, 'errors': errors, 'completed': completed,
                  'unbound_kinds': missing, 'next_kind': next_kind,
                  'pending_kinds': [key for key in kinds if key in pending]})
    return state


# LLM: 调用方显式给出的额度原样使用；只有已开启有限配额的owner随账本状态在稳态与追赶期之间切换。
# 函数用途: 解析并校验本拍配额对账的目录项与时间额度。
def _quota_maintenance_budget(home, quota_max_entries, quota_max_ms):
    import math

    from .owner_quota import owner_quota_enabled, owner_quota_reconcile_pending

    if quota_max_entries is None or quota_max_ms is None:
        catch_up = owner_quota_enabled(home.owner_home_dir) and owner_quota_reconcile_pending(home.owner_home_dir)
        if quota_max_entries is None:
            quota_max_entries = _QUOTA_CATCH_UP_MAX_ENTRIES if catch_up else _QUOTA_STEADY_MAX_ENTRIES
        if quota_max_ms is None:
            quota_max_ms = _QUOTA_CATCH_UP_MAX_MS if catch_up else _QUOTA_STEADY_MAX_MS
    if (type(quota_max_entries) is not int or quota_max_entries <= 0
            or type(quota_max_ms) not in (int, float) or not math.isfinite(quota_max_ms) or quota_max_ms <= 0):
        raise ValueError('invalid_quota_maintenance_budget')
    return quota_max_entries, quota_max_ms


# LLM: maintenance.json只保存配额对账的标量进度与完成标记，不复制可重达数百KB的目录摘要表。
# 函数用途: 裁剪配额对账游标中的大目录表与批次缓存，供maintenance.json轻量持久化。
def _compact_quota_maintenance_cursor(cursor):
    if not isinstance(cursor, dict):
        return cursor
    result = {k: v for k, v in cursor.items()
              if k not in ('dir_stamps', 'base_rows', 'scan_rows', 'dir_batch', 'prep', 'root_settlement', 'orphans')}
    prep = cursor.get('prep')
    if isinstance(prep, dict):
        # 宽目录尚未产生计费项时，原生枚举位置已耐久推进。
        result['prep_position'] = {key: prep[key] for key in ('parts', 'after', 'enumerated', 'dir_offset', 'block_skip')
                                   if key in prep}
    return result


def _active_quota_observation(storage):
    # 整轮暂停清理时配额独自写摘要；正常通道则只更新它自己的游标，另一份可仍是上轮旧值。
    if storage.get('deferred_reason'):
        return storage.get('quota_reconciliation')
    return storage.get('cursors', {}).get('cache_tmp_trash')


def _quota_observation_cursor(report, now):
    cursor = _compact_quota_maintenance_cursor(report['cursor'])
    if report['complete'] and (cursor.get('unlistable') or cursor.get('drift')):
        cursor['quota_retry_at'] = (report['quota_retry_at'] if 'quota_retry_at' in report
                                   else now + _OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS)
    return cursor


def _reuse_completed_quota_observation(home, previous, now):
    """同一维护周期仅复用已完成且经原有界元数据核验的配额观察；未知仍回到原续扫。"""
    if not isinstance(previous, dict) or previous.get('complete') is not True:
        return None
    from .owner_quota import (
        _QUOTA_LOCK_BASENAME,
        _locked_owner_quota,
        _quota_cursor_table,
        _read_quota_ledger,
        _verified_quota_baseline,
        _write_quota_ledger,
    )

    root = Path(home.owner_home_dir)
    with _locked_owner_quota(root / _QUOTA_LOCK_BASENAME, blocking=False):
        ledger = _read_quota_ledger(root)
        cursor = ledger.get('reconcile_cursor')
        if not isinstance(cursor, dict) or cursor.get('complete') is not True:
            return None
        if (_timestamp(previous.get('quota_retry_at')) > now
                and (cursor.get('unlistable') or cursor.get('drift'))):
            # 其它通道仍可续作；保留实际错误和原期限，不重新枚举或把账本称为可信。
            return {'complete': True, 'scanned_entries': 0, 'used_bytes': ledger['used_bytes'],
                    'inode_count': ledger['inode_count'], 'cursor': cursor, 'quota_retry_at': previous['quota_retry_at']}
        if (_quota_cursor_table(cursor) is None
                or not _verified_quota_baseline(root, ledger, touched=('', 'data'))):
            return None
        # 原核验推进有界轮转位置；仍沿原配额锁/写者持久化，不能跨片只反复核表前缀。
        _write_quota_ledger(root, ledger)
        return {'complete': True, 'scanned_entries': 0, 'used_bytes': ledger['used_bytes'],
                'inode_count': ledger['inode_count'], 'cursor': cursor, 'reused_completed': True}


# LLM: 配额对账只读元数据并在原配额锁内写配额账，不删除任何owner内容，因此不随保留策略不安全而停摆；
#   沿原quota锁非阻塞获取，避免maintenance→quota与既有quota→JSON锁序死锁。C/W必须经原transition提交，非C/W需已持原state锁。
# 函数用途: 在保留或回执适配被延期时仍推进一片配额对账，返回不含目录表的简短回执。
def _deferred_quota_reconciliation(home, *, state_locked, max_entries, max_ms, now=None,
                                   include_cursor=False, previous=None):
    from .owner_quota import (
        OwnerQuotaLockContention,
        OwnerQuotaUnavailable,
        reconcile_owner_quota_slice,
    )

    if not state_locked:
        return {'complete': False, 'deferred_reason': 'retention_not_safe'}
    if now is None:
        now = time.time()

    # 函数用途: 执行一片非阻塞配额对账。
    def operation():
        completed = _reuse_completed_quota_observation(home, previous, now)
        return completed if completed is not None else reconcile_owner_quota_slice(
            home.owner_home_dir, max_entries=max_entries, max_ms=max_ms, blocking=False)
    try:
        report = operation()
    except OwnerQuotaLockContention:
        return {'complete': False, 'deferred_reason': 'quota_busy'}
    except OwnerQuotaUnavailable:
        return {'complete': False, 'deferred_reason': 'quota_unavailable'}
    summary = {'complete': report['complete'], 'scanned_entries': report['scanned_entries'],
               'used_bytes': report['used_bytes'], 'inode_count': report['inode_count']}
    if report.get('reused_completed') is True:
        summary['reused_completed'] = True
    cursor = _quota_observation_cursor(report, now)
    if 'quota_retry_at' in cursor:
        summary['usage_authoritative'] = False
        summary.update({key: cursor[key] for key in ('quota_retry_at', 'unlistable', 'drift') if key in cursor})
    if include_cursor:
        summary['cursor'] = cursor
    elif not report['complete']:
        summary['progress'] = {key: cursor[key] for key in (
            'scanned', 'last_relpath', 'settling', 'settling_rel', 'prep_position',
        ) if key in cursor}
    return summary


# LLM: 日周期尚未到期且已有上一拍完整保留头与storage_maintenance状态时返回True；到日周期仍走完整维护。
# 函数用途: 判断当前维护触发是否属于同一日周期内的存储/配额续扫。
def _quota_only_continuation_due(owner_home: Path, previous: dict[str, Any], current: float) -> bool:
    from .storage_lanes import LANE_BINDINGS

    policy = read_json_object_report(owner_home / "retention.json", context="owner_maintenance.policy").payload
    if not bool(policy.get("maintenance_enabled", True)):
        return False
    interval = _positive_interval(policy.get("maintenance_interval_seconds"))
    last_attempt = _timestamp(previous.get("last_attempt_at"))
    if interval <= 0 or last_attempt <= 0 or current - last_attempt >= interval:
        return False
    if _pin_scan_held(previous, current, interval):
        # 配额和本库自证通道可以独立推进。续片携带原扫描未完事实，不复用全局删除许可。
        return (_retention_policy_matches(owner_home, previous)
                and previous.get("apply_outcome") in ("applied", "refused", "legal_hold")
                and isinstance(previous.get("storage_maintenance"), dict))
    # 源扫描未完必须重新进入保留服务，不能只续配额后清掉它的partial责任。
    if previous.get('retention_scan_partial') is True:
        return False
    # 跨拍领域欠账只能复用同一策略的安全结论；缺少来源指纹或策略变化须重新运行保留服务。
    storage = previous.get('storage_maintenance', {})
    if isinstance(storage, dict) and any(key in LANE_BINDINGS for key in storage.get('pending_kinds') or ()):
        if not _retention_policy_matches(owner_home, previous):
            return False
    # 高水位提前到期是一轮新的维护，必须重新分派领域并刷新last_attempt节拍。
    if _maintenance_pressure_due(owner_home, previous, current, last_attempt):
        return False
    if previous.get("apply_outcome") not in ("applied", "refused", "legal_hold"):
        return False
    return isinstance(previous.get("storage_maintenance"), dict)


def advance_requested_candidate_index(base_home, config, commit_owner, *, on_corrupt):
    """仅补建读者报修的 owner 投影，不消费保留清理或缺省维护节拍。"""
    from ..memory_store.candidate_index_repair import step

    def advance(home):
        with owner_maintenance_target(home.owner_home_dir) as current_owner:
            if not current_owner:
                return True
            report = _advance_candidate_read_index(
                home, lambda operation: commit_owner(home.owner_id, operation), config=config, raise_on_error=True,
            )
            return report is None or not report['pending']

    return step(base_home, advance, on_corrupt=on_corrupt)


def _advance_candidate_read_index(home, commit_transition, *, config=None, raise_on_error=False):
    """只推进已有候选账的索引。协调者仅在候选服务原有短写叶消费末门。"""
    import sqlite3
    import stat
    from functools import partial

    from ..common.global_write_commit import execute_global_write, global_write_commit_scope
    from ..contracts.diagnostics import redact_diagnostic_text
    from ..memory_store.candidates import CandidateIndexAdvance, CandidateStoreCorruptError
    from ..memory_store.owner_resources import build_owner_candidates, build_owner_memory_quota
    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from .owner_policy import resolve_effective_owner_policy
    from .owner_quota import OwnerQuotaExceeded, OwnerQuotaLockContention, OwnerQuotaUnavailable

    if not _canonical_owner_home(home):
        return None
    path = Path(home.owner_memory_candidates_jsonl)
    if not is_real_directory_within(home.owner_home_dir, path.parent):
        return None
    try:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise NoFollowPathError("候选清单必须是单链接的普通文件")
        quota = build_owner_memory_quota(home, resolve_effective_owner_policy(home))
        if commit_transition is None:
            service = build_owner_candidates(home, quota)
            advance = service.advance_read_index_progress(budget=RetentionScanBudget.default(config))
        else:
            with global_write_commit_scope(commit_transition):
                service = execute_global_write(lambda: build_owner_candidates(home, quota), require_scope=True)
                advance = service.advance_read_index_progress(
                    budget=RetentionScanBudget.default(config),
                    commit=partial(execute_global_write, require_scope=True),
                )
    except (BlockingIOError, OwnerQuotaLockContention):
        advance = CandidateIndexAdvance.CONTENDED
    except (CandidateStoreCorruptError, OSError, OwnerQuotaExceeded, OwnerQuotaUnavailable, sqlite3.Error) as exc:
        if raise_on_error:
            raise
        return {
            "pending": False,
            "code": "CANDIDATE_INDEX_MAINTENANCE_FAILED",
            "error_type": type(exc).__name__,
            "message": redact_diagnostic_text(str(exc))[:1024],
            "side_effects": "projection_only",
            "next_action": "检查候选清单、私有索引和当前配额。修复报告的原因后等待下一次 owner 维护。",
        }
    return {"pending": not advance.ready, "advance_status": advance.value}


# LLM: 在日周期内仅推进配额对账或剩余storage_maintenance适配器并刷新宿主目录行，不重跑apply_owner_retention与七项日维护步骤。
# 函数用途: 执行日周期内的轻量续扫片并原子更新maintenance.json。
def _run_quota_continuation_slice(state_path, home, previous, current, *,
                                  quota_max_ms=None, quota_max_entries=None, config=None, include_global_indexes=False,
                                  archive_cursor=None, runs_cursor=None):
    from types import SimpleNamespace

    from .home_retention import maintenance_fence, require_maintenance_fence
    from .owner_quota import owner_quota_reconcile_pending, refresh_owner_quota_host_rows

    raw_entries, raw_ms = quota_max_entries, quota_max_ms
    storage = deepcopy(previous.get('storage_maintenance', {}))
    require_schema_generation(previous)
    require_schema_generation(storage)
    expected = maintenance_fence(previous)
    require_maintenance_fence(storage, expected)
    pin_pending = previous.get('retention_scan_partial') is True
    # 未在本车道启用的共享索引要保留续点，但它不能让已经完成的整轮重新入队。
    pending_here = set(storage.get('pending_kinds') or ())
    if not include_global_indexes:
        pending_here.discard('global_indexes')
    quota_only = (
        previous.get('maintenance_partial') is not True
        or storage.get('deferred_reason') in ('retention_not_safe', 'coordinator_adapter_protocol_required')
        or (not storage.get('errors')
            and set(storage.get('unbound_kinds') or ()) <= {'global_indexes'}
            and pending_here <= {'cache_tmp_trash'})
    )
    # 旧维护回执的投影欠账也由本地续作继承。
    lanes = storage.get('preservation_lanes', storage.get('coordinator_lanes'))
    if isinstance(lanes, dict) and (lanes.get('pending_kinds') or lanes.get('errors')):
        quota_only = False
    candidate_index = storage.get('candidate_read_index')
    if (storage.get('capacity_maintenance_deferred') or storage.get('capacity_source_cursor')
            or isinstance(candidate_index, dict) and candidate_index.get('pending') is True
            or any(isinstance(storage.get(step), dict) and storage[step].get('pending') is True
                   for step in ('turn_file_pack', 'wake_ledger_pack', 'task_record_pack'))):
        quota_only = False
    if (storage.get('retention_deletion_safe') is False
            and previous.get('apply_outcome') == 'applied' and not previous.get('legal_hold')
            and not previous.get('retention_scan_partial')
            and _retention_errors_path_scoped(previous.get('load_errors'))):
        quota_only = False
    pressure_due = pin_pending and _maintenance_pressure_due(
        home.owner_home_dir, previous, current, _timestamp(previous.get('last_attempt_at')),
    )
    if pressure_due:
        quota_only = False
    auxiliary = {}
    first_errors = {}
    applied = not pin_pending and previous.get('apply_outcome') == 'applied' and not previous.get('legal_hold')
    own_store = SimpleNamespace(load_errors=tuple(previous.get('load_errors') or ()),
                                legal_hold=bool(previous.get('legal_hold', False)))
    # Only the ordinary owner writer passes this cursor, with the same decision fence and an
    # unchanged policy fingerprint. The page still reloads THIS owner's policy/holds before
    # borrowing any file; no old cursor or carried 'applied' bit confers deletion authority.
    if archive_cursor is not None:
        auxiliary['daily_archive_locks'] = _daily_archive_lock_page(home, own_store, current, archive_cursor)
    if runs_cursor is not None:
        auxiliary['run_workspace_locks'] = _run_workspace_lock_page(home, own_store, current, runs_cursor, previous)
    local_cursor = _partial_store_cursor(previous, 'local_store_events_maintenance')
    if local_cursor is not None and (applied or _own_store_deletion_safe(own_store, home)):
        auxiliary['local_store_events_maintenance'] = _run_owner_event_slice(
            home, now=current, config=config, cursor=local_cursor)

    # 归档、派生记录等单独续页时不重开一轮配额。新产生的脏账、原有欠账仍当场处理。
    if (quota_only and previous.get('maintenance_partial') is True and not pending_here
            and storage.get('continuation_pending') is False
            and not owner_quota_reconcile_pending(home.owner_home_dir, require_ledger=True)):
        storage['maintenance_epoch'] = expected[1] + 1
        continuation = False
    elif not quota_only:
        retention_stub = SimpleNamespace(
            load_errors=tuple(previous.get('load_errors') or ()),
            legal_hold=bool(previous.get('legal_hold', False)),
            applied=previous.get('apply_outcome') == 'applied',
            scan_partial=pin_pending,
        )
        storage = run_owner_storage_maintenance_slice(
            home, previous, retention_stub, now=current,
            first_errors=first_errors,
            quota_max_ms=raw_ms, quota_max_entries=raw_entries,
            state_locked=True, config=config,
            include_global_indexes=include_global_indexes,
            local_events_already_ran='local_store_events_maintenance' in auxiliary,
            local_events_store_absent=_local_events_store_absent(auxiliary.get('local_store_events_maintenance')))
        continuation = bool(storage.get('continuation_pending', storage.get('partial', False)))
        storage = {**storage, 'maintenance_epoch': expected[1] + 1}
    else:
        quota_max_entries, quota_max_ms = _quota_maintenance_budget(home, raw_entries, raw_ms)
        report = _deferred_quota_reconciliation(
            home, now=current,
            state_locked=True, max_entries=quota_max_entries, max_ms=quota_max_ms,
            include_cursor=not storage.get('deferred_reason'),
            previous=_active_quota_observation(storage))
        continuation = report['complete'] is False and report.get('deferred_reason') != 'retention_not_safe'
        if storage.get('deferred_reason'):
            storage.update(maintenance_epoch=expected[1] + 1, continuation_pending=continuation,
                           quota_reconciliation=report)
        else:
            storage.pop('quota_reconciliation', None)
            cursor = report.pop('cursor', None)
            cursors = storage.setdefault('cursors', {})
            if isinstance(cursor, dict):
                cursors['cache_tmp_trash'] = cursor
            elif 'deferred_reason' in report:
                cursors['cache_tmp_trash'] = {**cursors.get('cache_tmp_trash', {}), 'complete': False,
                                              'deferred_reason': report['deferred_reason']}
            pending = [key for key in storage.get('pending_kinds') or () if key != 'cache_tmp_trash']
            if not report['complete']:
                pending.append('cache_tmp_trash')
            storage.update(maintenance_epoch=expected[1] + 1, items=int(report.get('scanned_entries', 0)), bytes=0,
                           completed=['cache_tmp_trash'] if report['complete'] else [],
                           pending_kinds=pending,
                           partial=bool(pending) or bool(storage.get('errors')) or bool(storage.get('unbound_kinds')),
                           continuation_pending=continuation)

    signals = {}
    derived = previous.get('derived_records_pruned', {})
    if derived.get('partial') is True and applied:
        auxiliary['derived_records_pruned'] = _prune_local_store_derived_records(
            home.owner_home_dir, now=datetime.fromtimestamp(current, timezone.utc), cursor=derived.get('cursor'))
    elif derived.get('partial') is True and pin_pending:
        previous_policy = SimpleNamespace(scan_partial=True, applied=previous.get('apply_outcome') == 'applied',
                                          legal_hold=own_store.legal_hold, load_errors=own_store.load_errors)
        auxiliary['derived_records_pruned'] = _pending_derived_index(home, previous_policy, previous, current)
    if 'derived_records_pruned' in auxiliary:
        signals = _projection_signals(auxiliary['derived_records_pruned'])
    continuation = continuation or any(report.get('partial') is True for report in auxiliary.values())

    pin_state = previous.get('retention_pin_pacing', {})
    if pin_pending and pin_state.get('candidate_pending') is True:
        from ..memory_store.retention import continue_candidate_node_retention

        candidate = continue_candidate_node_retention(
            home, now=datetime.fromtimestamp(current, timezone.utc), config=config,
            policy_fingerprint=previous.get('retention_policy_fingerprint'),
        )
        auxiliary['candidate_node_continuation'] = candidate
        auxiliary['retention_pin_pacing'] = {**pin_state, 'candidate_pending': candidate['pending']}

    # 函数用途: 校验维护CAS前像并写入配额续扫后的维护状态。
    def finish():
        canonical = _maintenance_marker(state_path, context='owner_maintenance.fence')
        require_maintenance_fence(canonical, expected)
        payload = {**previous, 'schema_generation': 1, 'maintenance_epoch': expected[1] + 1,
                   'schema_version': 'owner-maintenance.v1', 'maintenance_partial': continuation or pin_pending,
                   'storage_maintenance': storage, **auxiliary}
        if pressure_due:
            payload['maintenance_independent_attempt_at'] = current
        # 这些投影分页的权威进度在各自存储中，回执可能只写待续或已发布水位。
        lanes = storage.get('lane_reports', {})
        pins = lanes.get('subagents', {})
        tools = lanes.get('tool_outputs', {})
        opaque_progress = (
            (pins.get('deferred_reason') == 'pins_incomplete'
             and not pins.get('errors') and not pins.get('skipped', {}).get('pin_lock_busy'))
            or (tools.get('deferred_reason') in ('tool_output_offset_pages', 'tool_output_index_compaction')
                and not tools.get('errors'))
        )
        _record_partial_progress(None, payload, previous, current, opaque_progress=opaque_progress)
        _record_daily_review(state_path.parent.parent, payload)
        _publish_with_failures(state_path, payload, expected, current, first_errors, auxiliary)
        _maybe_release_owner_pins(state_path.parent.parent, payload)
        refresh_owner_quota_host_rows(state_path.parent.parent, ('data', ''))
        # 续扫会写新的物理维护版本，原保留裁决仍属于其唯一 epoch。
        outcome = str(previous.get('apply_outcome') or '')
        decision_epoch = previous.get('retention_decision_epoch', 0)
        if type(decision_epoch) is not int or not 0 < decision_epoch <= expected[1]:
            decision_epoch = 0  # 旧状态没有原裁决的代次，不能拿最近一次续扫代次补造。
        return OwnerMaintenanceResult(
            True, str(previous.get('status') or 'success'), None,
            apply_outcome=outcome,
            isolated_error_count=int(previous.get('isolated_error_count') or 0),
            failed_action_count=int(previous.get('failed_action_count') or 0),
            epoch=decision_epoch, carried=True,
            reasons=_refusal_reasons(outcome, previous.get('load_errors')),
            target=str(state_path.parent.parent), **signals)

    return finish()


#   默认只发布副本，依赖原件存在性的读口切换未闭合前禁止删除；未知kind保持partial但不制造忙循环。
#   延期路径仍推进一片配额对账（C/W经原transition，普通维护经已持state锁），已开启有限配额或显式传入配额额度时，
#   一轮未走完保留待续；配额关闭的owner不因对账未完把维护标成每拍待续。
# 函数用途: 在普通维护周期分批核配额并安全封存旧回执，明确保留未接线和延期责任。
def configure_owner_capacity_maintenance(root, *, running, host=None, timeout=0, stale_after_seconds=None):
    """连接 Gateway 的宿主运行边界与 owner 库存维护的有界工位；stale_after_seconds 是无人监管核查的陈旧阈值。"""
    from ..subagents.services.persistence.owner_capacity import (
        resume_owner_capacity_maintenance,
        shutdown_owner_capacity_maintenance,
    )

    if running:
        return resume_owner_capacity_maintenance(root, stale_after_seconds=stale_after_seconds)
    return shutdown_owner_capacity_maintenance(root, timeout=timeout, host=host, fence=True)


# 函数用途: 一个所有者的通道共用读租约，逐次查当前见证和域版本，不沿用上一次的事务快照。
def _lane_fence_reader(stack, path):
    from ..io.readonly_sqlite import (
        _ProjectionSQLiteConnection,
        _read_wal_generation,
        readonly_sqlite_connection,
    )
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_recovery_pending
    from ..runtime_db.repository import RuntimeRepository
    from . import owner_state

    current = CoreStateIO.maintenance.route(path)
    if current.moved is False or not current.require_route():
        # 旧件仍在原旁锁内，每次读最新文件，发表前另走原路由核验。
        return lambda: read_json_object_report(path, context='owner_maintenance.adapter_fence').payload
    owner = stack.enter_context(owner_state._owner(current.root))
    repo = RuntimeRepository(owner_state.runtime_db_path(current.root), read_only=True, existing_only=True)
    witness = stack.enter_context(owner_state._witness_reader(repo, current.root))
    ticket = owner_state._ticket(witness, owner)
    if not ticket or not ticket.published:
        raise owner_state.OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
    db = stack.enter_context(readonly_sqlite_connection(
        owner.path, stable_wal_snapshot=True, require_private_directory=False))
    # 无侧车的冷库可能是 immutable 读。中途出现 WAL 时，不能把打开时的旧页当作实时围栏。
    cold = [(leaf, _read_wal_generation(leaf)) for leaf, conn in ((repo.db_path, witness), (owner.path, db))
            if isinstance(conn, _ProjectionSQLiteConnection) and conn._verified_cold_wal]
    snapshot = current.first or current.snapshot()
    payload = snapshot.payload(current.domain)

    # 函数用途: 每次均验证当前户、票据和路由，只有同一版本的行不必重新装配。
    def read():
        nonlocal snapshot, payload
        owner.check()
        if runtime_db_recovery_pending(repo.db_path) or runtime_db_recovery_pending(owner.path):
            raise RuntimeDatabaseDeferred('recovery_intent')
        if owner_state._ticket(witness, owner) != ticket:
            raise owner_state.OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
        db.execute("BEGIN")
        try:
            if db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
                raise owner_state.OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
            status = owner_state._status(db, current.domain, ticket)
            if status.state != 'imported' or not status.rev:
                raise owner_state.OwnerStateError("OWNER_STATE_DELTA_PENDING")
            if snapshot.epoch != ticket.epoch:
                raise owner_state.OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
            if snapshot.revision != status.rev:
                snapshot = replace(snapshot, revision=status.rev, rows=owner_state._read_all(db, current.domain))
                payload = snapshot.payload(current.domain)
            owner.check()
            owner.state_file(ticket)
            if any(not version[0] or _read_wal_generation(leaf) != version for leaf, version in cold):
                raise owner_state.OwnerStateError("OWNER_STATE_READ_BUSY")
            return payload
        finally:
            db.rollback()

    return read


def run_owner_storage_maintenance_slice(home, previous, retention, *, now,
                                        quota_max_ms=None, quota_max_entries=None, state_locked=False,
                                        config=None, include_global_indexes=False, local_events_already_ran: bool = False,
                                        local_events_store_absent: bool = False, first_errors=None):
    from ..gateway_parts.owner_retention import seal_gateway_receipts_slice
    from ..gateway_parts.paths import gateway_paths_from_root
    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from ..settings.config import AgentConfig
    from ..settings.live_switches import refresh_live_switches
    from .home_retention import (
        maintenance_fence,
        preservation_receipt,
        require_maintenance_fence,
        storage_kind_registry,
    )
    from .owner_quota import (
        OwnerQuotaLockContention,
        owner_quota_reconcile_pending,
        reconcile_owner_quota_slice,
    )
    from .runtime_paths import runtime_paths_for_agent
    from .storage_lanes import (
        LANE_BINDINGS,
        LANE_EVICTION_ORDER,
        LANE_PROJECTION_BINDINGS,
        STORAGE_LANE_SLICE_ENTRIES,
        StorageLaneBudget,
        StorageLaneRequest,
        resolve_storage_lane,
        validate_lane_receipt,
    )

    if first_errors is None:
        first_errors = {}

    def advance_creation_root_retirement(state):
        if retention.legal_hold or not state_locked:
            return
        state.pop('capacity_maintenance_deferred', None)
        from ..conversation.agent_activity import maintain_registered_creation_roots
        from ..subagents.services.persistence.owner_capacity import (
            maintain_owner_capacity,
            owner_capacity_source_page,
        )

        def advance_capacity():
            cursor = previous.get('storage_maintenance', {}).get('capacity_source_cursor', {})
            state.pop('capacity_source_error', None)
            state.pop('capacity_maintenance_step', None)
            try:
                source, next_cursor = owner_capacity_source_page(home, cursor)
            except (OSError, ValueError) as error:
                first_errors.setdefault('owner_capacity', _LaneFailure(type(error).__name__, str(error)))
                state.update(capacity_maintenance_deferred=True, continuation_pending=True,
                             capacity_source_error={'type': type(error).__name__, 'errno': getattr(error, 'errno', None)})
                return
            if next_cursor:
                state['capacity_source_cursor'] = next_cursor
                state['continuation_pending'] = True
            else:
                state.pop('capacity_source_cursor', None)
            unresolved = state.get('creation_root_retirement', {}).get('registration_unavailable')
            if source or unresolved:
                completed = maintain_owner_capacity(home)
                if completed is False:
                    state.update(capacity_maintenance_deferred=True, continuation_pending=True)
                else:
                    state.pop('capacity_maintenance_step', None)

        if _retention_policy_missing(retention):
            advance_capacity()
            return

        prior = previous.get('storage_maintenance', {}).get('creation_root_retirement', {})
        after_project = prior.get('after_project', '') if isinstance(prior, dict) else ''
        if not isinstance(after_project, str):
            after_project = ''

        def step():
            return maintain_registered_creation_roots(home, after_project, now=now,
                                                      deadline=time.monotonic() + 0.040, limit=24)

        state['creation_root_retirement'] = step()
        # 先完成本拍的已提交读取，再唤醒同一库存库的维护写者。
        advance_capacity()

    # 基础Home的默认身份元数据可为空；只按原解析器的精确local/main路径补齐，显式冲突仍由下方门拒绝。
    home = _default_identity_home(home)

    scan_limits = RetentionScanBudget.default(config)
    lane_ms = float(getattr(config, 'retention_scan_slice_ms', _OWNER_LANE_SLICE_MS))
    lane_budget_seconds = len(LANE_BINDINGS) * (lane_ms / 1000)
    registry = storage_kind_registry()
    projection_kinds = set(LANE_PROJECTION_BINDINGS)
    global_allowed = include_global_indexes

    def advance_candidate_read_index(state):
        if not state_locked:
            return
        state.pop('candidate_read_index', None)
        # 必要索引可在保全期间修复。候选账的清理义务由索引专用发表原样继承。
        report = _advance_candidate_read_index(home, None, config=config)
        if report is not None:
            if 'error_type' in report:
                first_errors['candidate_read_index'] = _LaneFailure(report['error_type'], report['message'])
            state['candidate_read_index'] = report
            state['continuation_pending'] |= report['pending']

    # 下面三个打包步骤只做规范身份的本户：非规范范围不猜归属，和候选索引同一规则（通道记 CANONICAL_OWNER_SCOPE_REQUIRED）。
    # 本版建立的每轮上下文包和运行事实（事实带本版归属标记），结算满宽限后打包进本户月段；旧版写的不打包。
    # 一拍一页，自带升代门、保全和休息期。
    def advance_turn_file_pack(state):
        if not state_locked or not _canonical_owner_home(home):
            return
        from . import pack_turn_files_slice

        prior = previous.get('storage_maintenance', {}).get('turn_file_pack', {})
        report = pack_turn_files_slice(home, prior, now=float(now))
        state['turn_file_pack'] = report
        state['continuation_pending'] |= report['pending']

    # 本版发布的调度轮次唤醒（信号带本版归属标记），轮次离开调度库、唤醒处理满宽限后，其已处理信封与去重记录
    # 打包进本户月段、删原件和两把锁；旧版写的不打包。一拍一页，自带升代门、保全和休息期。
    def advance_wake_ledger_pack(state):
        if not state_locked or not _canonical_owner_home(home):
            return
        from . import pack_wake_ledgers_slice

        prior = previous.get('storage_maintenance', {}).get('wake_ledger_pack', {})
        report = pack_wake_ledgers_slice(home, prior, now=float(now))
        if 'detail' in report:
            first_errors['wake_ledger_pack'] = _LaneFailure(report['reason'], report['detail'])
        state['wake_ledger_pack'] = report
        state['continuation_pending'] |= report['pending']

    # 有归属的任务记录（含旧版调度根链接）和它的历史成员，结算满宽限后成对打包进本户月段。
    # 一拍一页，自带升代门、保全和休息期。
    def advance_task_record_pack(state):
        if not state_locked or not _canonical_owner_home(home):
            return
        from ..gateway_parts.io import try_existing_file_transition_at
        from . import pack_task_records_slice

        prior = previous.get('storage_maintenance', {}).get('task_record_pack', {})
        report = pack_task_records_slice(home, prior, now=float(now), borrow=try_existing_file_transition_at)
        state['task_record_pack'] = report
        state['continuation_pending'] |= report['pending']

    pressure = _owner_pressure(home)
    order = (LANE_EVICTION_ORDER + tuple(kind.kind for kind in registry if kind.kind not in LANE_EVICTION_ORDER)
             if pressure and pressure.get('level') in ('high', 'critical') else None)
    lane_reports, lane_fallbacks = {}, []
    source_revisions = deepcopy(previous.get('storage_maintenance', {}).get('projection_source_revisions', {}))
    if not isinstance(source_revisions, dict):
        raise ValueError('INVALID_PROJECTION_SOURCE_REVISIONS: '
                         'storage_maintenance.projection_source_revisions requires JSON object; '
                         f'actual_type={type(source_revisions).__name__}; storage lanes not started')
    carried_checks = previous.get('storage_maintenance', {}).get('projection_check_pending', [])
    if (not isinstance(carried_checks, list)
            or len(carried_checks) > len(projection_kinds)
            or any(not isinstance(key, str) or key not in projection_kinds for key in carried_checks)
            or len(set(carried_checks)) != len(carried_checks)):
        raise ValueError('INVALID_PROJECTION_SOURCE_REVISIONS: '
                         'storage_maintenance.projection_check_pending requires registered projection kind list; '
                         f'actual_type={type(carried_checks).__name__}; '
                         f'count={len(carried_checks) if isinstance(carried_checks, list) else "unavailable"}; '
                         f'max_count={len(projection_kinds)}; storage lanes not started')
    projection_check_only = set()

    # 审计查询的索引在可删的账号上也要跟上新明细：清理做完一轮以后，只核对来源，变了才续这一份投影。
    def index_follows(key):
        return key == 'task_call_telemetry' and deletion_allowed(key)

    def schedule_projection_checks(pending, adapters):
        candidates = {key for key in projection_kinds & adapters.keys() if (not deletion_allowed(key) or index_follows(key))
                      and (not isinstance(source_revisions.get(key), dict)
                           or source_revisions[key].get('supported') is not False)}
        checks = (candidates - pending) | (set(carried_checks) & pending & candidates)
        for key in checks.copy():
            previous_source = source_revisions.get(key)
            if not (isinstance(previous_source, dict) and previous_source.get('supported') is True
                    and _canonical_owner_home(home)):
                continue
            if (key == 'task_call_telemetry' and not index_follows(key) and not retention.legal_hold
                    and isinstance(config, AgentConfig)):
                cursor = original.get('cursors', {}).get(key, {})
                if (cursor.get('legacy_pack_verified') is not True or
                        (cursor.get('legacy_pack_empty') is True and _legacy_task_pack_needed(home.owner_home_dir))):
                    continue
            projection = resolve_storage_lane(key, projection_only=True)
            probe = getattr(projection, 'maintenance_source_revision', None)
            # 读取失败继续交给原调度器记账；仅来源未变的已完成投影可跳过入队。
            try:
                if callable(probe) and probe(home) == previous_source.get('revision'):
                    checks.discard(key)
                    pending.discard(key)
            except (OSError, ValueError):
                continue
        projection_check_only.update(checks)
        return sorted(pending | checks)

    # LLM: 仅解析冻结入口并透传原写门；未合入时保留，领域异常由原调度器处理。
    # 函数用途: 将领域通道接到原调度器，未合入的入口只做保留核验。
    def lane_adapter(kind):
        # LLM: 通道持有游标副本；仅通过严格回执校验的游标可返回原发布者。
        # 函数用途: 在原预算内调用通道，严格校验回执后才向调度器提交游标。
        def step(cursor, budget):
            if kind.kind == 'global_indexes' and not global_allowed:
                return {'cursor': cursor, 'complete': False, 'items': 0, 'bytes': 0}
            if kind.kind == 'local_events' and local_events_already_ran:
                # 本拍已执行旧事件切片：无 local.db（no_local_store）且通道无续点时无需额外页回收，直接收口；
                # 存在真实 local.db 时延后到下一拍，避免同拍双扫并确保 local_events 通道（含增量 VACUUM）照常运行。
                has_lane_continuation = bool(
                    cursor.get('after') or cursor.get('cycle_pending') or cursor.get('phase')
                )
                return {
                    'cursor': cursor,
                    'complete': local_events_store_absent and not has_lane_continuation,
                    'items': 0,
                    'bytes': 0,
                }
            outer = StorageLaneBudget(budget['items'], budget['bytes'], budget['deadline'])
            bounded = outer.capped(items=scan_limits.max_entries, size=scan_limits.max_bytes, ms=lane_ms)
            if bounded.exhausted():
                return {'cursor': cursor, 'complete': False, 'items': 0, 'bytes': 0}
            if kind.kind in projection_kinds and not _canonical_owner_home(home):
                raise ValueError('CANONICAL_OWNER_SCOPE_REQUIRED')
            projection_only = not deletion_allowed(kind.kind)
            held, following = cursor, kind.kind in projection_check_only and index_follows(kind.kind)
            if following:
                projection_only, cursor = True, held.get('index', {})
            projection = (resolve_storage_lane(kind.kind, projection_only=True)
                          if projection_only and kind.kind in projection_kinds else None)
            probe = getattr(projection, 'maintenance_source_revision', None)
            probe = probe if callable(probe) else None
            before = probe(home) if probe is not None else None
            previous_source = source_revisions.get(kind.kind, {})
            if projection_only and kind.kind in projection_kinds and probe is None:
                source_revisions[kind.kind] = {'supported': False}
            pack_projection = False
            legacy_pack_needed = None
            if (kind.kind == 'task_call_telemetry' and projection_only and not following and not retention.legal_hold
                    and isinstance(config, AgentConfig)):
                from ..observability.telemetry_ledger import maintain_tool_call_projection_lane

                pack_projection = projection is maintain_tool_call_projection_lane
            if kind.kind in projection_check_only:
                if pack_projection and cursor.get('legacy_pack_empty') is True:
                    legacy_pack_needed = _legacy_task_pack_needed(home.owner_home_dir)
                needs_first_pack = pack_projection and (
                    cursor.get('legacy_pack_verified') is not True or legacy_pack_needed is True)
                if not needs_first_pack and (probe is None or (isinstance(previous_source, dict)
                        and previous_source.get('supported') is True
                        and previous_source.get('revision') == before)):
                    return {'cursor': held, 'complete': True, 'items': 0, 'bytes': 0}
                if pack_projection and not needs_first_pack:
                    # 工具卷变化只重开工具投影续片，已完成的旧文件封段仍留在本轮。
                    cursor = {**cursor, 'legacy_pack_complete': True}
            # 已确认需要实际刷新才转入领域待办；预算/yield前未到达的check必须跨拍保持只检查身份。
            if not following:  # 只跟索引的续片下一拍仍只跟索引，不能当成新一轮清理
                projection_check_only.discard(kind.kind)
            lane = (projection if projection_only and kind.kind in projection_kinds
                    else resolve_storage_lane(kind.kind, projection_only=projection_only))
            if lane is None:
                lane_fallbacks.append(kind.kind)
                return preservation_receipt(kind, home, cursor, budget)
            pacing = {}
            raw = None
            if kind.kind == 'task_call_telemetry' and not projection_only and isinstance(config, AgentConfig):
                try:
                    refresh_live_switches(config)
                except (OSError, ValueError):
                    # 冷静期来源不可用时保留本片续点。刷新始终发生在领域写门之前。
                    raw = {'cursor': cursor, 'complete': False, 'items': 0, 'bytes': 0,
                           'deferred_reason': 'legacy_segment_policy_unavailable'}
            if raw is None:
                # 入队后可能已经执行过别的通道，交给领域前重新确认本户策略。
                if not retention_safe and not projection_only and not _own_store_deletion_safe(retention, home):
                    return {'cursor': cursor, 'complete': False, 'items': 0, 'bytes': 0}
                request = StorageLaneRequest(kind=kind.kind, home=home, now=float(now), cursor=cursor,
                    budget=bounded, legal_hold=bool(retention.legal_hold),
                    include_global_indexes=kind.kind == 'global_indexes' and global_allowed,
                    pressure=pressure, commit=None, config=config)
                if kind.kind == 'runtime_history':
                    from ..runtime_db.history_retention import maintain_runtime_history_lane

                    if lane is maintain_runtime_history_lane:
                        raw = lane(request, report_pacing=True)
                        pacing = {key: raw.pop(key) for key in ('catchup_rounds', 'paused_for_headroom')}
                    else:
                        raw = lane(request)
                    # 原样发布旧库重建的持久事实，附加值不进入通道合同校验。
                    if isinstance(raw, dict) and isinstance(raw.get('legacy_rebuild'), dict):
                        pacing['legacy_rebuild'] = raw.pop('legacy_rebuild')
                elif (pack_projection and bounded.max_items > 1
                      and cursor.get('legacy_pack_complete') is not True):
                    # 共享本拍的总预算，工具投影持续有新数据时仍留出封段机会。
                    projection_budget = bounded.capped(items=bounded.max_items // 2,
                        size=bounded.max_bytes, ms=bounded.remaining_ms() / 2)
                    raw = lane(replace(request, budget=projection_budget))
                else:
                    raw = lane(request)
            receipt = validate_lane_receipt(raw)
            if retention_safe and not projection_only and not pacing and not receipt['complete']:
                # 空目录只推进阶段，不为每个空阶段重新排一整拍。重复阶段、延期、实际工作均交还调度器。
                # 函数用途: 只认通道明确交还的阶段和已完成根，普通分页游标仍一片一页。
                def stage(position):
                    name = position.get('phase')
                    if isinstance(name, str) and name:
                        return name
                    if position.get('configured_done') is True:
                        return 'configured_done'
                    if position.get('direct_done') is True:
                        return 'direct_done'
                    return None

                phases = set() if cursor.get('complete') else {stage(cursor)}
                while not receipt['complete'] and len(phases) < bounded.max_items:
                    phase = stage(receipt['cursor'])
                    if (not phase or phase in phases
                            or any(value for key, value in receipt.items() if key not in ('cursor', 'bytes'))
                            or bounded.exhausted(size=receipt['bytes'])):
                        break
                    phases.add(phase)
                    require_maintenance_fence(read_fence(), expected)
                    consumed = receipt['bytes']
                    remaining = replace(bounded, max_bytes=bounded.max_bytes - consumed)
                    if remaining.exhausted():
                        break
                    receipt = validate_lane_receipt(lane(replace(request, cursor=receipt['cursor'], budget=remaining)))
                    receipt['bytes'] += consumed
            if probe is not None:
                after = probe(home)
                if receipt['complete'] and before == after:
                    source_revisions[kind.kind] = {'supported': True, 'revision': after}
                elif before != after:
                    source_revisions.pop(kind.kind, None)
                    receipt['complete'] = False
                    receipt['deferred_reason'] = 'projection_source_changed'
            if pack_projection:
                from ..observability.task_call_retention import advance_legacy_pack_without_unlink

                # 封段 SQLite 的伴生文件也会改变目录代次，先完成本拍工具投影的来源复核。
                if legacy_pack_needed is None:
                    legacy_pack_needed = _legacy_task_pack_needed(home.owner_home_dir)
                if not legacy_pack_needed:
                    receipt['cursor'].pop('legacy_pack_complete', None)
                    receipt['cursor'].update(legacy_pack_verified=True, legacy_pack_empty=True)
                else:
                    if receipt['cursor'].pop('legacy_pack_empty', False):
                        receipt['cursor'].pop('legacy_pack_verified', None)
                    try:
                        refresh_live_switches(config)
                    except (OSError, ValueError):
                        receipt.setdefault('deferred_reason', 'legacy_segment_policy_unavailable')
                    else:
                        advance_legacy_pack_without_unlink(request, receipt)
            if following:
                receipt['cursor'] = {**held, 'index': receipt['cursor']}
            elif index_follows(kind.kind) and receipt['complete'] and 'index' in receipt['cursor']:
                source_revisions[kind.kind] = {'supported': True, 'revision': receipt['cursor']['index']['revision']}
            _lane_failure(first_errors, kind.kind, receipt.get('errors'))
            lane_reports[kind.kind] = {**{key: value for key, value in receipt.items() if key != 'cursor'},
                                       **pacing}
            # S0-5：积压年龄与推迟原因进入进程内维护健康账（只计量）。
            from ..observability import health_metrics

            health_metrics.MAINTENANCE.record_receipt(
                kind.kind, oldest_due_age_seconds=receipt.get('oldest_due_age_seconds'),
                deferred_reason=receipt.get('deferred_reason'), item_errors=len(receipt.get('errors') or ()))
            return {key: receipt[key] for key in ('cursor', 'complete', 'items', 'bytes')}
        return step

    # LLM: 通道本拍运行过才更新该事实：带回执则原样覆盖，不带则表示已无需改建而移除；未运行的拍沿用上次（状态深拷贝自带）。
    # 函数用途: 把 runtime_history 通道的旧库改建回执发布为 storage_maintenance.legacy_rebuild。
    def publish_legacy_rebuild(state):
        if 'runtime_history' not in lane_reports:
            return
        rebuild = lane_reports['runtime_history'].get('legacy_rebuild')
        if rebuild is None:
            state.pop('legacy_rebuild', None)
        else:
            state['legacy_rebuild'] = rebuild

    raw_entries, raw_ms = quota_max_entries, quota_max_ms
    quota_max_entries, quota_max_ms = _quota_maintenance_budget(home, quota_max_entries, quota_max_ms)
    original = previous.get('storage_maintenance', {})
    require_schema_generation(original)
    retention_safe = _retention_deletion_safe(retention)
    if retention_safe:
        # 正常保留轮由原进程会话通道续扫，保全投影不加入该轮的跨拍探测。
        projection_kinds.discard('process_sessions')
    # 只有读引用的通道必须等全户扫描结束。
    own_store_safe = not retention_safe and _own_store_deletion_safe(retention, home)

    def deletion_allowed(name):
        return retention_safe or (own_store_safe and name not in _PIN_READING_LANES)

    # 保留服务有自己的分页。它尚未取证完毕时，空的待办集也代表本轮已经清完。
    expired, pass_started_at = _storage_lane_pass_anchor(original, float(now))
    same_pass = (not expired and previous.get('maintenance_partial') is True
                 and (original.get('retention_deletion_safe') is retention_safe
                      or (retention_safe and 'unbound_kinds' in original))
                 and previous.get('legal_hold') == retention.legal_hold
                 and not _daily_cleanup_due(home.owner_home_dir, previous, now)
                 and not _maintenance_pressure_due(home.owner_home_dir, previous, now,
                                                   _timestamp(previous.get('last_attempt_at')))
                 and _retention_policy_matches(home.owner_home_dir, previous))

    # 旧轮次中未绑定的领域首次取得资格时补进来。只跑过投影的入口仍欠删除工作。
    def remaining(adapters):
        added = set(original.get('unbound_kinds') or ()) & adapters.keys()
        if (added & LANE_BINDINGS.keys()) - _PIN_READING_LANES - LANE_PROJECTION_BINDINGS.keys():
            added.update(k for k, lane in LANE_PROJECTION_BINDINGS.items() if lane != LANE_BINDINGS[k])
        return (added | set(original.get('pending_kinds') or ())) & adapters.keys()

    # 函数用途: 同轮续页只排仍欠账的附属步骤。跨日、换策略或资格改变会重新核验。
    def advance_pending(state):
        for error in state['errors']:
            first_errors.setdefault(error['kind'], _LaneFailure(error['error_type'], error['error_message']))
        creation = original.get('creation_root_retirement')
        if (not same_pass or not isinstance(creation, dict) or original.get('capacity_maintenance_deferred')
                or original.get('capacity_source_cursor')
                or creation.get('registration_unavailable') or creation.get('after_project')):
            advance_creation_root_retirement(state)
        for name, advance in (('candidate_read_index', advance_candidate_read_index),
                              ('turn_file_pack', advance_turn_file_pack),
                              ('wake_ledger_pack', advance_wake_ledger_pack),
                              ('task_record_pack', advance_task_record_pack)):
            prior = original.get(name)
            if not same_pass or not isinstance(prior, dict) or prior.get('pending') is not False:
                advance(state)

    if not retention_safe:
        state = run_storage_maintenance_slice(original, {})
        reconciliation = original.get('quota_reconciliation')
        if (not same_pass or not isinstance(reconciliation, dict) or reconciliation.get('complete') is not True
                or owner_quota_reconcile_pending(home.owner_home_dir, require_ledger=True)):
            reconciliation = _deferred_quota_reconciliation(
                home, now=now,
                state_locked=state_locked, max_entries=quota_max_entries, max_ms=quota_max_ms,
                previous=_active_quota_observation(original) if original.get('continuation_pending') else None)
        state.update(continuation_pending=reconciliation['complete'] is False and reconciliation.get(
                         'deferred_reason') != 'retention_not_safe',
                     deletion_enabled=False, quota_reconciliation=reconciliation,
                     deferred_reason='retention_not_safe')
        from ..observability import health_metrics

        health_metrics.MAINTENANCE_OWNER_DEFERRED.add(state['deferred_reason'])
        if state_locked:
            lane_adapters = {kind.kind: lane_adapter(kind)
                             for kind in registry if kind.kind in LANE_BINDINGS
                             and (deletion_allowed(kind.kind) or kind.kind in projection_kinds)
                             and (kind.kind != 'global_indexes' or global_allowed)}
            # 同资格续片只恢复原待续集合（空集合也有意义）；删除证明首次完成才纳入尚未合格的领域。
            #   本轮到最长时长时改开新一轮（见 _storage_lane_pass_anchor）。
            previous_lanes = original.get('preservation_lanes', original.get('coordinator_lanes'))
            if ((original.get('continuation_pending') or same_pass) and original.get('retention_deletion_safe') is not True
                    and isinstance(previous_lanes, dict) and not expired):
                pending = remaining(lane_adapters)
                state['pending_kinds'] = schedule_projection_checks(pending, lane_adapters)
            else:
                state.pop('pending_kinds', None)
                pass_started_at = float(now)
            state['pass_started_at'] = pass_started_at
            state['retention_deletion_safe'] = retention_safe
            lane_state = run_storage_maintenance_slice(state, lane_adapters,
                max_items=len(LANE_BINDINGS) * STORAGE_LANE_SLICE_ENTRIES,
                max_seconds=lane_budget_seconds, order=order)
            for key in ('cursors', 'pending_kinds', 'next_kind', 'completed', 'errors', 'items', 'bytes', 'unbound_kinds'):
                state[key] = lane_state[key]
            state.pop('coordinator_lanes', None)
            state['preservation_lanes'] = {'ran': sorted(lane_reports), 'pending_kinds': lane_state['pending_kinds'],
                'errors': lane_state['errors'], 'fallback_kinds': sorted(set(lane_fallbacks))}
            publish_legacy_rebuild(state)
            state['continuation_pending'] = (state['continuation_pending'] or bool(lane_state['pending_kinds'])
                                             or bool(lane_state['errors']))
        state['pressure'] = pressure
        state['projection_source_revisions'] = source_revisions
        state['projection_check_pending'] = sorted(projection_check_only & set(state['pending_kinds']))
        advance_pending(state)
        return state
    if not state_locked:
        with CoreStateIO.maintenance.writer(_maintenance_state_path(home.owner_home_dir), lock=locked_json_path):
            return run_owner_storage_maintenance_slice(home, previous, retention, now=now,
                quota_max_ms=raw_ms, quota_max_entries=raw_entries, state_locked=True,
                first_errors=first_errors,
                config=config, include_global_indexes=include_global_indexes,
                local_events_already_ran=local_events_already_ran,
                local_events_store_absent=local_events_store_absent)

    expected = maintenance_fence(previous)

    # LLM: 旧布局持原锁：别人写不了这个文件，这一片里“还没搬进库”只认一次，之后每次只重读文件。万一这一片当中被搬走，
    #   写回执的 _publish_marker 会重新认路由、重新核围栏，不会写丢。已迁布局每次从同一域重读二元组，不将旧游标充当租约。
    # 函数用途: 给统一框架提供动作前/提交前的实时CAS来源。
    marker_path = _maintenance_state_path(home.owner_home_dir)
    if isinstance(config, AgentConfig):
        refresh_live_switches(config)
    # 同一维护拍用一次部署配置快照；关闭只影响之后发表的段。
    monthly_receipts = getattr(config, 'gateway_receipt_monthly_partitions', False) is True
    root = runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace']
    paths = gateway_paths_from_root(root)

    def runtime_directory_pending(name):
        return (is_real_directory_within(home.owner_home_dir, paths.root / name)
                or not (paths.root / 'archive' / 'runtime-files.sqlite3').is_file()
                and is_real_directory_within(home.owner_home_dir, paths.root / 'archive' / name))

    # LLM: 只扫描元数据，沿原quota锁非阻塞获取，避免maintenance→quota与既有quota→JSON锁序死锁。
    # 函数用途: 把有界配额对账的真实位置和完成事实交给原维护状态。
    def quota_step(cursor, budget):
        remaining_ms = max(0.001, (budget['deadline'] - time.monotonic()) * 1000)
        try:
            report = (_reuse_completed_quota_observation(home, cursor, now)
                      if original.get('continuation_pending') else None)
            if report is None:
                report = reconcile_owner_quota_slice(home.owner_home_dir,
                    max_entries=min(quota_max_entries, budget['items']),
                    max_ms=min(quota_max_ms, remaining_ms), blocking=False)
        except OwnerQuotaLockContention:
            return {'cursor': {**cursor, 'complete': False, 'deferred_reason': 'quota_busy'},
                    'complete': False, 'items': 0, 'bytes': 0}
        return {'cursor': _quota_observation_cursor(report, now), 'complete': report['complete'],
                'items': report['scanned_entries'], 'bytes': 0}

    def receipt_isolations(cursor, report):
        if errors := report['errors'] or report.get('isolated_errors'):
            item = errors[0]
            text = item['reason'] if 'reason' in item else item['next_action']
            first_errors.setdefault('gateway_terminal', _LaneFailure(item['error_type'], text))
        previous = cursor.get('isolated_errors')
        by_path = {}
        for item in (*(previous if isinstance(previous, list) else ()), *report.get('isolated_errors', ())):
            if isinstance(item, dict) and isinstance(path := item.get('path'), str) and path:
                by_path.pop(path, None)
                by_path[path] = item
        return list(by_path.values())[-STORAGE_LANE_SLICE_ENTRIES:]

    # LLM: legal_hold不发布或删除回执；canonical根必须在当前owner且祖先均为真实目录，冷owner不创建Gateway。
    # 函数用途: 在剩余预算内封存已结算旧终态，封存段提交后删除松散原件（读口已统一经封存索引回读）。
    def receipt_step(cursor, budget):
        if retention.legal_hold:
            return {'cursor': {**cursor, 'complete': True, 'deferred_reason': 'legal_hold'},
                    'complete': True, 'items': 0, 'bytes': 0}
        max_ms = min(lane_ms, (budget['deadline'] - time.monotonic()) * 1000)
        if max_ms <= 0:
            return {'cursor': cursor, 'complete': False, 'items': 0, 'bytes': 0}
        from ..gateway_parts.owner_retention import (
            _RECEIPT_CAPTURE_DIRECTORY,
            GatewayReceiptStagingRetention,
        )
        staging = GatewayReceiptStagingRetention(
            getattr(config, 'gateway_receipt_staging_retention_days', 0),
            getattr(config, 'gateway_receipt_staging_max_entries', 0),
            getattr(config, 'gateway_receipt_staging_max_bytes', 0),
        )
        # 上轮各阶段已完成时，新周期必须重新核terminal，不沿用旧阶段跳过本周期候选。
        phase = cursor.get('runtime_directory') if not cursor.get('complete') else None
        if phase == 'receipt_locator_staging':
            from ..gateway_parts.owner_retention import (
                GatewayArchiveCoveragePending,
                prune_gateway_receipt_staging_slice,
            )

            try:
                report = prune_gateway_receipt_staging_slice(
                    paths, staging, now=now, max_entries=budget['items'],
                    max_ms=max_ms,
                    cursor=cursor.get('staging_cursor'), deadline=budget['deadline'],
                )
            except GatewayArchiveCoveragePending:
                return {'cursor': {**cursor, 'runtime_directory': None, 'complete': False},
                        'complete': False, 'items': 0, 'bytes': 0}
            next_phase = cursor.get('after_staging') if report['complete'] else phase
            complete = next_phase is None
            position = {**cursor, 'runtime_directory': next_phase, 'complete': complete,
                        'staging_cursor': report['cursor'], 'staging_removed_entries': report['removed_entries'],
                        'staging_removed_bytes': report['removed_bytes']}
            return {'cursor': position, 'complete': complete, 'items': report['scanned_entries'], 'bytes': 0}
        if phase == 'archived_turn_locks':
            from ..gateway_parts.owner_retention import retire_archived_gateway_turn_locks_slice

            report = retire_archived_gateway_turn_locks_slice(paths, before=now - 7 * 86400,
                max_entries=budget['items'], max_ms=max_ms,
                resume_after=cursor.get('archive_turn_lock_after', ''), deadline=budget['deadline'])
            position = {**cursor, 'archive_turn_lock_after': report['resume_after'],
                        'archive_turn_lock_errors': report['errors'],
                        'isolated_errors': receipt_isolations(cursor, report)}
            if report.get('locator_unavailable'):
                # 定位器丢失可发生在锁清理游标跨拍时。下一轮先恢复 locator，随后沿原游标继续。
                position.update(runtime_directory=None, complete=False)
            complete = report['complete'] and not report['errors']
            if complete and any(map(runtime_directory_pending, ('input_receipts', 'client_outbox'))):
                position.update(runtime_directory='input_receipts', complete=False)
                complete = False
            position['complete'] = complete
            return {'cursor': position, 'complete': complete, 'items': report['scanned_entries'], 'bytes': 0}
        if phase in {'input_receipts', 'client_outbox'}:
            from ..gateway_parts.runtime_file_retention import archive_terminal_slice
            if not runtime_directory_pending(phase):
                report = {'complete': True, 'scanned_entries': 0, 'bytes': 0, 'archived_entries': 0, 'errors': []}
            else:
                report = archive_terminal_slice(paths, directory=phase, before=now - 7 * 86400,
                    max_entries=budget['items'], max_bytes=budget['bytes'], max_ms=max_ms,
                    deadline=budget['deadline'])
            if report['errors']:
                # 该回执只附文件名，文件名可能含请求标识，日志保留原来的类型与所在阶段。
                kind = report['errors'][0]['error_type']
                first_errors.setdefault('gateway_terminal', _LaneFailure(kind, phase))
            position = {**cursor, **report}
            complete = report['complete'] and not report['errors']
            if complete and phase == 'input_receipts':
                position.update(runtime_directory='client_outbox', complete=False)
                complete = False
            return {'cursor': position, 'complete': complete, 'items': report['scanned_entries'], 'bytes': report['bytes']}
        safe_terminal = is_real_directory_within(home.owner_home_dir, paths.terminal)
        archive = paths.root / 'archive'
        manifest = archive / 'receipts-manifest.json'
        safe_archive = (is_real_directory_within(home.owner_home_dir, archive) and manifest.is_file() and not manifest.is_symlink())
        # 活跃续点独立于可选 locator 草稿清理。终态目录被删时仍沿原锁清掉已失效的计费副本。
        safe_capture = (is_real_directory_within(home.owner_home_dir, archive)
                        and is_real_directory_within(home.owner_home_dir, home.owner_home_dir.joinpath(*_RECEIPT_CAPTURE_DIRECTORY)))
        if not (safe_terminal or safe_archive or safe_capture):
            runtime_pending = any(map(runtime_directory_pending, ('input_receipts', 'client_outbox')))
            return {'cursor': {**cursor, 'complete': not runtime_pending, 'runtime_directory': 'input_receipts',
                               'deferred_reason': 'no_safe_gateway_terminal'},
                    'complete': not runtime_pending, 'items': 0, 'bytes': 0}
        options = {}
        if monthly_receipts:
            options['partition_time'] = now
        if staging.enabled:
            options['staging_time'] = now
        from ..gateway_parts.owner_retention import GatewayArchiveCoveragePending

        try:
            report = seal_gateway_receipts_slice(
                paths, before=now - 7 * 86400, max_entries=budget['items'],
                max_bytes=budget['bytes'], max_ms=max_ms, remove_loose=True,
                rebuild_only=not safe_terminal, resume_after=str(cursor.get('resume_after') or ''),
                deadline=budget['deadline'], owner_root=home.owner_home_dir, quota_config=config, **options,
            )
        except GatewayArchiveCoveragePending as exc:
            return {'cursor': {**cursor, 'complete': False, 'deferred_reason': 'receipt_locator_rebuild_pending'},
                    'complete': False, 'items': exc.scanned_entries, 'bytes': exc.consumed_bytes}
        prior_deferred = (cursor.get('deferred_requests') or ()
                          if not cursor.get('complete') and cursor.get('runtime_directory') is None else ())
        deferred_by_id = {}
        for item in (*prior_deferred, *report.get('deferred_requests', ())):
            if isinstance(item, dict):
                deferred_by_id[str(item.get('request_id') or item.get('entry') or len(deferred_by_id))] = item
        isolated_deferred = [key for key, item in deferred_by_id.items()
                             if item.get('reason') == 'receipt_archive_record_unreadable']
        for key in isolated_deferred[:-STORAGE_LANE_SLICE_ENTRIES]:
            del deferred_by_id[key]
        position = {'errors': report['errors'],
                    'isolated_errors': receipt_isolations(cursor, report),
                    'deferred_requests': list(deferred_by_id.values()),
                    'resume_after': report['resume_after'],
                    'reader_cutover_required': False, 'archived_requests': report['archived_requests']}
        if report.get('continuation_deferred_reason'):
            position['continuation_deferred_reason'] = report['continuation_deferred_reason']
        if report.get('continuation'):
            position['continuation'] = report['continuation']
        if report.get('directory_confirmation_pending'):
            position['directory_confirmation_pending'] = True
        if cursor.get('archive_turn_lock_after'):
            position['archive_turn_lock_after'] = cursor['archive_turn_lock_after']
        runtime_pending = any(map(runtime_directory_pending, ('input_receipts', 'client_outbox')))
        complete = report['complete'] and not report['errors']
        if complete:
            from ..gateway_parts.io import gateway_lock_writers_drained

            if gateway_lock_writers_drained(paths) and (paths.root / 'archive' / 'receipts-manifest.json').is_file():
                position.update(runtime_directory='archived_turn_locks', complete=False)
                complete = False
            elif runtime_pending:
                position.update(runtime_directory='input_receipts', complete=False)
                complete = False
            if staging.enabled and is_real_directory_within(home.owner_home_dir, archive / 'receipt-locator-staging'):
                position.update(after_staging=position.get('runtime_directory'),
                                runtime_directory='receipt_locator_staging', complete=False)
                complete = False
        position['complete'] = complete
        return {'cursor': position, 'complete': complete,
                'items': report['scanned_entries'], 'bytes': report['bytes']}

    def session_pair_step(cursor, budget):
        from ..conversation.session_pair_rate import (
            SESSION_PAIR_RETENTION_MAX_FILES,
            SessionPairRetentionRequest,
            cleanup_session_pair_rates,
        )

        if retention.legal_hold:
            return {'cursor': {**cursor, 'complete': True, 'deferred_reason': 'legal_hold'},
                    'complete': True, 'items': 0, 'bytes': 0}
        return cleanup_session_pair_rates(SessionPairRetentionRequest(
            home, now, cursor, min(budget['items'] or SESSION_PAIR_RETENTION_MAX_FILES, SESSION_PAIR_RETENTION_MAX_FILES),
            budget['bytes'] or 8 * 1024 * 1024, budget['deadline']))

    # 每种原领域均显式绑定；除显式写适配器外只核规范锚点并保留，不复制领域清理器。
    # 函数用途: 固定本类别元数据，避免闭包误用最后一个类别。
    def preserve_adapter(kind):
        # LLM: 不写领域存储；完整回执只表示本拍保留核验，不表示正文或引用已全量验证。
        # 函数用途: 在统一预算及CAS保护下执行一次只读锚点核验。
        def step(cursor, budget):
            return preservation_receipt(kind, home, cursor, budget)
        return step

    adapters = {kind.kind: lane_adapter(kind) if kind.kind in LANE_BINDINGS else preserve_adapter(kind) for kind in registry
                if kind.kind not in {'cache_tmp_trash', 'gateway_terminal', 'session_pair_rate'}}
    adapters.update(cache_tmp_trash=quota_step, gateway_terminal=receipt_step, session_pair_rate=session_pair_step)
    original = {**original, 'schema_generation': expected[0], 'maintenance_epoch': expected[1]}
    if same_pass:
        original['pending_kinds'] = sorted(remaining(adapters))
    elif (not original.get('continuation_pending', False)
            or original.get('retention_deletion_safe') is False or expired):
        # 新一轮：全部通道重新排入；本轮到最长时长时也在这里开新一轮（见 _storage_lane_pass_anchor）。
        original.pop('pending_kinds', None)
        pass_started_at = float(now)
    original['pass_started_at'] = pass_started_at
    with ExitStack() as readers:
        read_fence = _lane_fence_reader(readers, marker_path)
        state = run_storage_maintenance_slice(original, adapters,
            max_items=quota_max_entries + len(adapters) + len(LANE_BINDINGS) * STORAGE_LANE_SLICE_ENTRIES,
            max_seconds=max(0.1, quota_max_ms / 1000 + 0.05) + lane_budget_seconds,
            read_fence=read_fence, order=order)
    state['retention_deletion_safe'] = retention_safe
    state['projection_source_revisions'] = source_revisions
    state['projection_check_pending'] = sorted(projection_check_only & set(state['pending_kinds']))
    state.pop('deferred_reason', None)
    # 正常通道由 cache_tmp_trash 发布进度，延期时的旧摘要不能继续报告待扫。
    state.pop('quota_reconciliation', None)
    state['lane_fallback_kinds'] = sorted(set(lane_fallbacks))
    state['lane_reports'] = lane_reports
    publish_legacy_rebuild(state)
    state['pressure'] = pressure
    state.pop('coordinator_deferred', None)
    # 无上限owner仍发布观察用量；一旦启动扫描，欠账须续到完成，不能遗留目录流至次日。
    state['continuation_pending'] = bool(state['errors']) or any(
        (key != 'global_indexes' or global_allowed)
        for key in state['pending_kinds'])
    state['deletion_enabled'] = False
    advance_pending(state)
    return state


# LLM: 游标仅为本日来源位置，最多选择八个已有库；未完成库单列续作，不把后页漏掉当完成。
# 函数用途: 在同一maintenance.json轮转库，避免一拍维护全部历史工作区。
def _maintenance_store_page(paths, home, cursor, *, limit=8):
    from ..memory_store.retention_scan import set_owner_local_store_round

    owner_home = Path(home)
    window = _STORE_DISCOVERY_WINDOW.get()
    in_window = window is not None and window.home == owner_home
    round_state = (
        window.round_state
        if in_window
        else (cursor._round if isinstance(cursor, _StorePageCursor) else None)
    )
    position = _StorePageCursor(cursor or {}, round_state=round_state)
    position['_resuming'] = cursor is not None
    pending = set(position.get('pending', ()))
    if in_window and window.absent_pending:
        pending.difference_update(window.absent_pending)
        position['pending'] = sorted(pending)
    candidates = [path for path in sorted(paths) if position.get('mode') != 'pending' or str(path.relative_to(home)) in pending]
    after = position.get('after', '')
    remaining = [path for path in candidates if str(path.relative_to(home)) > after]
    if not remaining:
        remaining = candidates
    selected = remaining[:limit]
    more = len(remaining) > len(selected)
    position['more'] = more
    new_after = str(selected[-1].relative_to(home)) if selected else ''
    position['after'] = new_after
    if in_window and round_state is not None:
        if more:
            set_owner_local_store_round(owner_home, round_state)
        else:
            _retire_discovery_mode(owner_home, position, window.mode_key)
    return selected, position


# LLM: 只按实际partial回执保留欠账；分页结尾转入准确未完库集合，不伪造完成范围。
# 函数用途: 合并本拍已提交来源位置，供下一拍恢复。
def _maintenance_store_position(selected, home, results, position):
    pending = set(position.get('pending', ()))
    for path, result in zip(selected, results, strict=True):
        ref = str(path.relative_to(home))
        if result.get('partial') is True:
            pending.add(ref)
        else:
            pending.discard(ref)
    more = position.pop('more')
    if not more:
        if isinstance(position, _StorePageCursor):
            position._round = None
        position.update(after='', mode='pending')
    position['pending'] = sorted(pending)
    resuming = position.pop('_resuming', False)
    return {'partial': more or bool(pending), 'cursor': position} if more or pending or resuming else {}


_ARCHIVE = ("data", "retired_business", "v1")
_RECEIPT = (*_ARCHIVE, "receipt.json")
# 单份旧业务源记录允许读取的字节上限。
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
# 每页退役归档最多处理的记录数。
_RETIREMENT_PAGE_COUNT = 24
# 这些集合包含旧业务记录。不迁移原渠道与命令审批记录。
_COLLECTIONS = frozenset({"autonomy_grants", "autonomy_policy", "scope_rules", "scope_task_rules",
                          "scope_task_scopes", "scope_task_constraints", "policy_command_rules", "policy_tool_config"})
# 同一页里读不出、无主或属主不符的记录最多重试三拍，之后隔离并继续分页。
_RETIREMENT_PAGE_ATTEMPTS_COUNT = 3
# 隔离归档只留坏记录前 64 KiB 原文（已脱敏）供核查，完整长度与摘要另记，原文件不动。
_QUARANTINE_RAW_BYTES = 64 * 1024
# 整步失败（收据或归档写不进）按次退避，最长一天；保留、FTS 与存储维护照常运行。
_RETIREMENT_RETRY_SECONDS = (300, 3600, 86400)
_RETIREMENT_CONTRACT_ERRORS = (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError, BackgroundCommitRefused)


def _read(root, parts):
    raw = read_bytes_beneath(root, parts, max_bytes=_MAX_SOURCE_BYTES)
    if raw is None:
        return None
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("BUSINESS_RETIREMENT_RECORD_INVALID")
    return result


def _publish(root, parts, value):
    write_bytes_atomic_beneath(
        root, parts, json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode(),
    )


def _archive(root, source, value):
    identity = hashlib.sha256("/".join(source).encode()).hexdigest()
    parts = (*_ARCHIVE, "records", identity[:2], identity + ".json")
    if _read(root, parts) is None:
        _publish(root, parts, {"source": source, "record": redact_bearer_values(value)})


def _thread_record(root, parts, thread, owner_id):
    selected = thread.metadata.get(SESSION_SPACE_KEY)
    roster = legacy_business_thread(thread)
    if selected is None and not roster:
        return
    if thread.owner_id not in ("", owner_id):
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    fields = {"thread_id": thread.thread_id, "selected_space": selected, "legacy_worker": roster}
    if roster:
        fields["identity"] = thread.metadata.get("background_agent")
        fields["controller"] = thread.metadata.get("business_controller") is True
    _archive(root, parts, fields)


def _assignment_record(root, parts, task, threads, owner_id):
    if not legacy_business_assignment(task):
        return False
    loader = threads.load_uncached if isinstance(threads, ThreadStore) else threads.load
    source = loader(task.sender_thread_id)
    target = loader(task.target_thread_id)
    # 早期线程记录没有 owner_id，读出为空串；与 _thread_record 一样按本 owner 目录里的旧记录处理。
    if any(thread.owner_id not in ("", owner_id) for thread in (source, target) if thread is not None):
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    # 先保存原终态或未决记录。未知效果保留原派发键、绑定和执行引用。
    _archive(root, parts, {
        "task_id": task.task_id,
        "status": task.status,
        "sender_thread_id": task.sender_thread_id,
        "target_thread_id": task.target_thread_id,
        "task_run_id": task.task_run_id,
        "conversation_request_id": task.conversation_request_id,
        "body_guidance_id": task.body_guidance_id,
        "dedupe_key": task.dedupe_key,
        "result_refs": task.result_refs,
        "business_context": task.metadata.get("business_context"),
        "disposition": ("original_terminal" if task.status in {"done", "failed", "cancelled"}
                        else "unknown_effect" if source is not None and target is not None else "orphaned"),
    })
    return task.status not in {"done", "failed", "cancelled"}


def archive_retired_wake(home, store, thread, task):
    """唤醒收口前把准确原记录放进同一 owner 私有归档。"""
    root = Path(home.owner_home_dir)
    owner = str(home.owner_id)
    parts = store.storage.root.absolute().relative_to(root.absolute()).parts
    _thread_record(root, (*parts, "threads", thread.thread_id + ".json"), thread, owner)
    if task is not None and _assignment_record(root, (*parts, "session_tasks", task.task_id + ".json"), task, store.threads, owner):
        return store.session_tasks.reconcile_legacy_retirement(task)
    return task


def _failure_code(exc):
    text = str(exc)
    return text if text.startswith("BUSINESS_RETIREMENT_") else type(exc).__name__


def _quarantine(root, source, code, attempts):
    """坏记录原文件不动：有界原文、长度与摘要连同原因码放进同一 owner 私有归档。"""
    from . import kept_files

    identity = hashlib.sha256("/".join(source).encode()).hexdigest()
    source_path = root.joinpath(*source)
    try:
        if kept_files.active_ref(source_path) is not None:
            raw = kept_files.read(source_path)
            if len(raw) > _MAX_SOURCE_BYTES:
                raw = None
        else:
            raw = read_bytes_beneath(root, tuple(source), max_bytes=_MAX_SOURCE_BYTES)
    except (OSError, ValueError):
        raw = None
    _publish(root, (*_ARCHIVE, "quarantine", identity[:2], identity + ".json"), {
        "source": list(source), "code": code, "attempts": attempts,
        "size": None if raw is None else len(raw),
        "sha256": None if raw is None else hashlib.sha256(raw).hexdigest(),
        "raw": None if raw is None else redact_bearer_values(
            raw[:_QUARANTINE_RAW_BYTES].decode("utf-8", errors="replace")),
    })


def _report_settled(store_root, task):
    """与唤醒收口同一去重键，任一路径先收口都只回报一次；只为真正收口的旧派活组装完整 Store。"""
    from types import SimpleNamespace

    from ..conversation.session_task_report import report_task_result
    from ..conversation.store import ConversationStore

    report_task_result(SimpleNamespace(conversation_store=ConversationStore(store_root, initialize=False)), task)


# LLM: 单条记录失败只记原因码，不挡同页其它记录；本页刚收口的旧派活沿原回报合同告知发起会话一次。
# 函数用途: 归档一页旧线程或旧派活记录，失败记录交给调用方按页有界重试。
def _archive_page(root, owner, store_parts, lane, names, failures):
    from ..conversation.session_tasks import SessionTaskStore

    storage = ConversationStorage(root.joinpath(*store_parts), initialize=False)
    threads = ThreadStore(storage)
    tasks = SessionTaskStore(storage) if lane == "session_tasks" else None
    for name in names:
        if not name.endswith(".json"):
            continue
        parts = (*store_parts, lane, name)
        try:
            if tasks is None:
                thread, error = threads.load_report_uncached(name[:-5])
                if error is not None:
                    raise ValueError("BUSINESS_RETIREMENT_THREAD_UNREADABLE")
                if thread is not None:
                    _thread_record(root, parts, thread, owner)
                continue
            try:
                task = tasks.load(name[:-5])
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ValueError("BUSINESS_RETIREMENT_TASK_UNREADABLE") from exc
            if task is None:
                continue
            if task.task_id != name[:-5]:
                raise ValueError("BUSINESS_RETIREMENT_TASK_ID_MISMATCH")
            if _assignment_record(root, parts, task, threads, owner):
                settled = tasks.reconcile_legacy_retirement(task)
                if settled is not None:
                    _report_settled(storage.root, settled)
        except _RETIREMENT_CONTRACT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 - 单条旧记录隔离，原因码进入有界重试与隔离归档。
            failures[parts] = _failure_code(exc)


def _archive_store_page(root, owner, state, failures, limit):
    from . import kept_files

    index = state["index"]
    parts, lane = tuple(state["stores"][index]), state["lane"]
    names = []
    lane_dir = root.joinpath(*parts, lane)
    try:
        if kept_files.active_dir(lane_dir) is not None:
            after = str(state["cursor"].get("kept_after") or "")
            names, next_after, done = kept_files.listing_page(lane_dir, "*.json", after=after, limit=limit)
            cursor = {} if done else {"kept_after": next_after}
        else:
            names, cursor, done = directory_page(root, (*parts, lane), state["cursor"], limit, require_dir_fd=False)
        _archive_page(root, owner, parts, lane, names, failures)
    except _RETIREMENT_CONTRACT_ERRORS:
        raise
    except Exception as exc:  # noqa: BLE001 - 整个车道读不出时同样有界重试后隔离，不挡其余库。
        failures[(*parts, lane)] = _failure_code(exc)
        done = True
    if not done:
        return {"cursor": cursor}, len(names)
    if lane == "threads":
        return {"lane": "session_tasks", "cursor": {}}, len(names)
    return {"index": index + 1, "lane": "threads", "cursor": {}}, len(names)


def _settle_position(root, owner, state, failures, step):
    """有失败且未满三次时原位置下拍重试；否则隔离失败记录并前进到 step。"""
    attempts = int(state.get("attempts") or 0) + 1 if failures else 0
    if failures and attempts < _RETIREMENT_PAGE_ATTEMPTS_COUNT:
        # 已归档记录与已收口派活重试时幂等跳过。
        return {**state, "attempts": attempts}, False
    quarantined = dict(state.get("quarantined") or {})
    for source, code in failures.items():
        _quarantine(root, source, code, attempts)
        quarantined[code] = quarantined.get(code, 0) + 1
        _logger.warning("BUSINESS_RETIREMENT_RECORD_QUARANTINED owner=%s code=%s source=%s",
                        owner, code, "/".join(source))
    return {**state, **step, "attempts": 0, "quarantined": quarantined}, True


def _archive_owner_data(root, owner, failures):
    catalog = ("data", "business", "catalog.json")
    for parts in (catalog, *(("data", "business_v13", name + ".json") for name in sorted(_COLLECTIONS))):
        try:
            value = _read(root, parts)
            if value is None:
                continue
            if parts == catalog and value.get("owner_id", owner) != owner:
                raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
            _archive(root, parts, value)
        except _RETIREMENT_CONTRACT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 - 同上，单个旧文件隔离。
            failures[parts] = _failure_code(exc)


def _fresh_receipt(owner):
    return {"schema": "business_retirement.v1", "owner_id": owner, "state": "pending", "stores": None,
            "index": 0, "lane": "threads", "cursor": {}, "attempts": 0, "quarantined": {}}


def _load_receipt(root, owner):
    """读不出、形状不符或属主不符的收据先隔离再从头重来；归档按来源幂等，重来不重复改原记录。"""
    try:
        state = _read(root, _RECEIPT)
        if state is None:
            return _fresh_receipt(owner)
        if state.get("owner_id") != owner:
            raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
        if state.get("state") == "complete":
            return state
        stores = state.get("stores")
        if not ((stores is None or (isinstance(stores, list) and all(isinstance(item, list) for item in stores)))
                and type(state.get("index")) is int and 0 <= state["index"] <= len(stores or ())
                and state.get("lane") in ("threads", "session_tasks") and isinstance(state.get("cursor"), dict)):
            raise ValueError("BUSINESS_RETIREMENT_RECEIPT_INVALID")
        return state
    except (OSError, ValueError) as exc:
        _quarantine(root, _RECEIPT, _failure_code(exc), 1)
        return _fresh_receipt(owner)


def retirement_due(root: Path, *, now: float | None = None, started_only: bool = False) -> bool:
    try:
        state = _read(root, _RECEIPT)
    except (OSError, ValueError):
        return True  # 坏收据由推进步骤隔离后重来。
    if state is None:
        return not started_only
    if state.get("state") == "complete":
        return False
    retry_at = state.get("retry_at")
    current = time.time() if now is None else now
    return not (isinstance(retry_at, (int, float)) and retry_at > current)


def retirement_retry_at(root: Path, *, now: float) -> float | None:
    """已开始未完成的退役迁移何时再到期（同 retirement_due 的 started_only 口径）；未开始或已完成为 None。"""
    try:
        state = _read(root, _RECEIPT)
    except (OSError, ValueError):
        return now  # 坏收据由推进步骤隔离后重来。
    if state is None or state.get("state") == "complete":
        return None
    retry_at = state.get("retry_at")
    return float(retry_at) if isinstance(retry_at, (int, float)) and retry_at > now else now


def advance_business_retirement(home) -> dict:
    """在现有 owner 维护事务内推进；每次至多处理一页记录，坏记录有界重试后隔离，切代收据照常推进。"""
    root = Path(home.owner_home_dir)
    owner = str(home.owner_id)
    state = loaded = _load_receipt(root, owner)
    if state.get("state") == "complete":
        return state
    state = {key: value for key, value in state.items() if key not in ("step_failures", "retry_at", "error_code")}
    advanced = True
    if state["stores"] is None:
        failures = {}
        _archive_owner_data(root, owner, failures)
        state, advanced = _settle_position(root, owner, state, failures, {
            "stores": [list(path.relative_to(root).parts) for path in owner_conversation_roots(home)],
            "index": 0, "lane": "threads", "cursor": {}})
    # 小 owner 一次维护即可走完；空车道也占一份预算，单次持锁处理量仍以一页为界。
    budget = _RETIREMENT_PAGE_COUNT
    while advanced and budget > 0 and state["stores"] is not None and state["index"] < len(state["stores"]):
        failures = {}
        step, used = _archive_store_page(root, owner, state, failures, budget)
        state, advanced = _settle_position(root, owner, state, failures, step)
        budget -= max(used, 1)
    if state["stores"] is not None and state["index"] == len(state["stores"]):
        state = {"schema": "business_retirement.v1", "owner_id": owner, "state": "complete",
                 "session_selection": "default", "stores_covered": len(state["stores"]),
                 "quarantined": state.get("quarantined") or {}}
    if state != loaded:
        # 本拍没有任何推进时不重写收据。
        _publish(root, _RECEIPT, state)
    return state


# LLM: 退役迁移与保留、FTS、存储维护隔离；整步失败只在收据记退避（收据也写不进时只留日志），两类执行合同错误照原规矩上抛。
# 函数用途: 推进一页退役迁移，失败时返回 deferred 而不中断本次 owner 维护。
def _advance_business_retirement_isolated(home, *, now):
    try:
        home = _default_identity_home(home)
        return advance_business_retirement(home)
    except _RETIREMENT_CONTRACT_ERRORS:
        raise
    except Exception as exc:  # noqa: BLE001 - 迁移失败不能挡住同 owner 其它维护或别的 owner。
        code = _failure_code(exc)
        owner = str(getattr(home, "owner_id", "") or "")
        failures = None
        try:
            root = Path(home.owner_home_dir)
            state = _read(root, _RECEIPT) or _fresh_receipt(owner)
            failures = int(state.get("step_failures") or 0) + 1
            if owner and state.get("owner_id") == owner and state.get("state") != "complete":
                delay = _RETIREMENT_RETRY_SECONDS[min(failures, len(_RETIREMENT_RETRY_SECONDS)) - 1]
                _publish(root, _RECEIPT, {**state, "step_failures": failures, "retry_at": now + delay,
                                          "error_code": code})
        except _RETIREMENT_CONTRACT_ERRORS:
            raise
        except Exception:  # noqa: BLE001 - 收据写不进时下拍再试，只留日志。
            failures = None
        _logger.warning("BUSINESS_RETIREMENT_DEFERRED owner=%s code=%s step_failures=%s", owner, code, failures)
        return {"state": "deferred", "error_code": code}
