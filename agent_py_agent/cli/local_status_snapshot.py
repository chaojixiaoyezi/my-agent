from __future__ import annotations

"""顶层 status 只读取已提交的状态，观察失败按区块报告。"""

import json
import math
import os
import sqlite3
import stat
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from ..agent.common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    NoFollowPathError,
    _portable_directory,
    open_directory_beneath,
    read_bytes_beneath,
)
from ..agent.contracts.owner_capacity_residual import (
    OWNER_CAPACITY_DATABASE_NAME,
    owner_capacity_directory,
    read_unsupervised_residual,
)
from ..agent.gateway_parts.daemon_control import RunningPidReport
from ..agent.gateway_parts.daemon_metadata import complete_process_identity
from ..agent.gateway_parts.paths import gateway_paths
from ..agent.io.readonly_sqlite import readonly_sqlite_connection
from ..agent.runtime_errors import runtime_error_report

_STATUS_FILE_BYTES = 1024 * 1024
_STATUS_ITEM_LIMIT = 100
_STATUS_SCAN_ENTRIES = 4096
_STATUS_SQLITE_SECONDS = 0.15
_STATUS_TIMELINE_PAYLOAD_BYTES = 8192
_SCANDIR_BY_FD = os.scandir in os.supports_fd


def snapshot_issue(status, error_code, next_action, *, facts: Mapping[str, object] | None = None):
    payload = {
        "status": status,
        "error_code": error_code,
        "effect_outcome": "not_started",
        "next_action": next_action,
    }
    if facts:
        payload.update(facts)
    return payload


def read_status_object(path: Path, context: str) -> tuple[dict, dict | None]:
    path = Path(os.path.abspath(path))
    try:
        raw = read_bytes_beneath(Path(path.anchor), path.parts[1:], max_bytes=_STATUS_FILE_BYTES)
        if raw is None:
            return {}, None
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("状态快照根节点须为 JSON 对象")
        return payload, None
    except ManagedFileReadLimitExceeded as exc:
        # 超限是可修复的体积问题，保留结构化字节事实，读端据此给出重建动作而不是笼统不可用。
        return {}, {**runtime_error_report(exc, context=context), "path": str(path),
                    "observed_bytes": exc.observed_bytes, "max_bytes": exc.max_bytes}
    except (OSError, ValueError, RecursionError) as exc:
        return {}, {**runtime_error_report(exc, context=context), "path": str(path)}


def _status_load_issue(code, error=None, *, facts: Mapping[str, object] | None = None):
    merged: dict[str, object] = {}
    if error:
        merged["load_error"] = error
    if facts:
        merged.update(facts)
    return snapshot_issue(
        "unavailable",
        code,
        "核对该区块所列的快照来源，等待原写入方提交后再查询 status。",
        facts=merged or None,
    )


def _gateway_process(paths, coverage):
    record, error = read_status_object(paths.pid, "cli.status.gateway_pid.read")
    if error:
        coverage["gateway_pid"] = _status_load_issue("STATUS_GATEWAY_PID_UNAVAILABLE", error)
    if not record:
        return record, RunningPidReport(None)
    if type(record.get("pid")) is not int:
        coverage["gateway_pid"] = _status_load_issue(
            "STATUS_GATEWAY_PID_INVALID",
            facts={"reason": "pid_must_be_integer", "source": str(paths.pid)},
        )
        return record, RunningPidReport(None)
    from ..agent.gateway_parts.daemon_control import check_running_pid_record

    running = check_running_pid_record(record)
    if running.load_error:
        coverage["gateway_pid"] = _status_load_issue("STATUS_GATEWAY_PID_UNVERIFIABLE", running.load_error)
    return record, running


@contextmanager
def _gateway_count_store(root):
    from ..agent.user_space.kept_files import db_path_for_root

    path = db_path_for_root(root, "gateway")
    try:
        path.lstat()
    except FileNotFoundError:  # absent: a file-only gateway has no kept store to open
        yield None
    else:
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as connection:
            yield connection


def _queue_count(folder, connection, root):
    from ..agent.user_space import kept_files

    path = Path(os.path.abspath(folder))
    descriptor = None
    try:
        try:
            if _SCANDIR_BY_FD:
                descriptor = open_directory_beneath(Path(path.anchor), path.parts[1:])
                source = descriptor
            else:
                source = _portable_directory(Path(path.anchor), path.parts[1:], create=False)
                if os.name == "nt" and any(
                    leaf.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    for leaf in (source, *source.parents)
                ):
                    raise NoFollowPathError("Gateway 队列目录链含重解析点")
        except FileNotFoundError:  # absent: migrated records need not have a physical queue directory
            if os.name == "nt" and connection is not None:
                # 虚拟队列没有实体叶；上面的整链重解析点判断未执行，仍须核实已存在的祖先。
                kept_files.verify_directory_path(Path(path.anchor), path)
            source = None
        if connection is not None:
            observed = kept_files.marked_gateway_queue_stats(connection, root, path, count_limit=_STATUS_SCAN_ENTRIES + 1)
            if observed is not None:
                count, _ = observed
                return min(count, _STATUS_SCAN_ENTRIES), count > _STATUS_SCAN_ENTRIES
        if source is None:
            return 0, False
        try:
            with os.scandir(source) as entries:
                count = sum(entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)
                            for entry in islice(entries, _STATUS_SCAN_ENTRIES))
                return count, next(entries, None) is not None
        except FileNotFoundError:  # absent: legacy queue disappeared before scanning
            return 0, False
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _queue_read_error(key, exc):
    return _status_load_issue("STATUS_QUEUE_UNAVAILABLE", runtime_error_report(
        exc, context=f"cli.status.gateway_queue.{key}.read",
    ))


def read_gateway_status_counts(paths, coverage, *, active_only=False):
    """统计指定队列目录，各目录超预算则报告未知及已观测下界。"""
    counts = {}
    errors = {}
    root = Path(os.path.abspath(paths.root))
    folders = [("pending", paths.inbox), ("processing", paths.processing)]
    if not active_only:
        folders += [("done", paths.done), ("failed", paths.failed), ("responses", paths.responses)]
    try:
        with _gateway_count_store(root) as connection:
            for key, folder in folders:
                try:
                    count, partial = _queue_count(folder, connection, root)
                    if partial:
                        errors[key] = snapshot_issue(
                            "partial", "STATUS_QUEUE_ENTRY_BUDGET", "使用 Gateway 队列查询按页核对。",
                            facts={"lower_bound": count, "entry_limit": _STATUS_SCAN_ENTRIES},
                        )
                    counts[key] = None if partial else count
                except (OSError, ValueError, sqlite3.Error) as exc:
                    counts[key] = None
                    errors[key] = _queue_read_error(key, exc)
    except (OSError, ValueError, sqlite3.Error) as exc:
        # 打开或退出共享只读快照失败，不能把同一代的数当作已核实。
        for key, _folder in folders:
            counts[key] = None
            errors[key] = _queue_read_error(key, exc)
    if errors:
        coverage["gateway_queues"] = snapshot_issue(
            "partial", "STATUS_QUEUE_COUNTS_INCOMPLETE", "按分项原因核查相应队列。", facts={"queues": errors},
        )
    return {key: counts[key] for key in ("pending", "processing")}, ({} if active_only else counts)


def _bounded_count(connection, table):
    # 表名只由固定调用点给出。LIMIT 先限制扫描，再对已扫描的集合计数。
    return connection.execute(
        f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} LIMIT ?)", (_STATUS_SCAN_ENTRIES + 1,),
    ).fetchone()[0]


def _local_timeline(connection, limit):
    if limit <= 0:
        return [], False
    # 老库没有 created_at 索引。先限住按 seq 倒序的候选，再沿用原时间排序。
    rows = connection.execute(
        """
        SELECT e.event_id, e.event_type, e.record_id, e.created_at, r.source_type, r.source_id, r.title,
               CASE WHEN length(CAST(e.payload_json AS BLOB)) <= ? THEN e.payload_json END AS payload_json
        FROM (SELECT * FROM events ORDER BY seq DESC LIMIT ?) e
        LEFT JOIN records r ON r.id = e.record_id
        ORDER BY e.created_at DESC, e.seq DESC LIMIT ?
        """,
        (_STATUS_TIMELINE_PAYLOAD_BYTES, _STATUS_SCAN_ENTRIES, limit),
    ).fetchall()
    if not rows:
        return [], False
    from ..agent.local_storage.models import LocalTimelineItem

    timeline = []
    partial = False
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
            if not isinstance(payload, dict):
                raise ValueError("时间线载荷根节点须为 JSON 对象")
            created_at = float(row["created_at"])
            if not math.isfinite(created_at):
                raise ValueError("时间线时间须为有限数值")
        except (ValueError, TypeError, RecursionError):
            partial = True
            continue
        if row["payload_json"] is None:
            partial = True
        timeline.append(LocalTimelineItem(
            event_id=row["event_id"], event_type=row["event_type"], record_id=row["record_id"],
            source_type=row["source_type"] or str(payload.get("source_type", "")),
            source_id=row["source_id"] or str(payload.get("source_id", "")),
            title=row["title"] or str(payload.get("title", "")), payload=payload, created_at=created_at,
        ))
    return timeline, partial


def _local_store_status(agent, limit, coverage):
    paths = agent.runtime_paths
    path = Path(paths["local_store_path"])
    stats = {"db_path": str(path), "files_dir": str(paths["local_store_files_dir"]),
             "events_path": str(paths["local_store_events_path"]), "fts5_enabled": None,
             "record_count": None, "event_count": None}
    deadline = time.monotonic() + _STATUS_SQLITE_SECONDS
    try:
        with readonly_sqlite_connection(path, blocking=False, deadline=deadline, stable_wal_snapshot=True) as connection:
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            connection.row_factory = sqlite3.Row
            previous_limit = connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _STATUS_FILE_BYTES)
            try:
                connection.execute("BEGIN")
                fts_enabled = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records_fts'"
                ).fetchone() is not None
                record_count = _bounded_count(connection, "records")
                event_count = _bounded_count(connection, "events")
                timeline, timeline_partial = _local_timeline(connection, limit)
            finally:
                connection.set_progress_handler(None, 0)
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_limit)
                connection.rollback()
    except (OSError, sqlite3.Error, ValueError) as exc:
        error = runtime_error_report(exc, context="cli.status.local_store.read")
        coverage["local_store"] = _status_load_issue("STATUS_LOCAL_STORE_UNAVAILABLE", error, facts={"source": str(path)})
        coverage["timeline"] = _status_load_issue("STATUS_TIMELINE_UNAVAILABLE", error, facts={"source": str(path)})
        return stats, []
    stats["fts5_enabled"] = fts_enabled
    for key, count in (("record_count", record_count), ("event_count", event_count)):
        if count <= _STATUS_SCAN_ENTRIES:
            stats[key] = count
    unknown_counts = {key: _STATUS_SCAN_ENTRIES + 1 for key in ("record_count", "event_count") if stats[key] is None}
    if unknown_counts:
        coverage["local_store"] = snapshot_issue(
            "partial", "STATUS_LOCAL_STORE_COUNT_BUDGET", "用本地存储诊断命令核对完整计数。",
            facts={"count_lower_bounds": unknown_counts},
        )
    if limit and (event_count > _STATUS_SCAN_ENTRIES or timeline_partial):
        coverage["timeline"] = snapshot_issue(
            "partial", "STATUS_TIMELINE_WINDOW_INCOMPLETE", "用 my-agent timeline 核对完整时间线。",
            facts={"scan_limit": _STATUS_SCAN_ENTRIES, "payload_byte_limit": _STATUS_TIMELINE_PAYLOAD_BYTES},
        )
    return stats, timeline


def _subagent_board(agent, limit, coverage):
    path = Path(agent.runtime_paths["subagent_workspace"]) / "subagent_board.json"
    snapshot, error = read_status_object(path, "cli.status.subagent_board.read")
    summary = snapshot.get("summary")
    hot = snapshot.get("hot_list")
    recent = snapshot.get("recent")
    generated = snapshot.get("generated_at")
    valid = (isinstance(summary, dict) and isinstance(hot, list) and isinstance(recent, list)
             and type(generated) in (int, float) and math.isfinite(generated))
    if not valid:
        if error and "observed_bytes" in error:
            coverage["subagents"] = snapshot_issue(
                "unavailable", "STATUS_SUBAGENT_BOARD_OVERSIZED",
                "旧版看板快照超过状态读取上限；运行 my-agent subagents-board 重新生成有界快照后再查询 status。",
                facts={"source": str(path), "observed_bytes": error["observed_bytes"], "max_bytes": error["max_bytes"]},
            )
        else:
            coverage["subagents"] = _status_load_issue(
                "STATUS_SUBAGENT_BOARD_UNAVAILABLE", error,
                facts={
                    "source": str(path),
                    "reason": "invalid_board_shape" if snapshot else "board_snapshot_missing_or_unreadable",
                },
            )
        return SimpleNamespace(summary={}, hot_list=[], recent=[], shared_progress=[])
    coverage["subagents"] = snapshot_issue(
        "partial", "STATUS_SUBAGENT_BOARD_HISTORICAL",
        "如需实时状态，在现有会话执行 /status 或显式生成子代理看板。",
        facts={"source": str(path), "generated_at": generated, "age_seconds": round(max(0.0, time.time() - generated), 1)},
    )
    return SimpleNamespace(
        summary=summary, hot_list=_board_items(hot), recent=_board_items(recent[:limit]), shared_progress=[],
    )


# LLM: RF-W8 只读 owner 容量投影里被维护标为 unsupervised_active_runs 的项目，经轻量合同与只读 SQLite，
#   不加载子代理持久化栈、不触发维护、不建库；容量库未建时不展示，读失败按区块报告。这些占用不会被自动释放。
# 函数用途: 把无人监管的残留容量占用放进 status 覆盖区块 capacity_residual_unsupervised。
def _capacity_residual(agent, coverage):
    workspace = getattr(getattr(agent, "home_paths", None), "owner_workspace_dir", None)
    if not isinstance(workspace, str | Path) or not str(workspace).strip():
        return
    path = owner_capacity_directory(workspace) / OWNER_CAPACITY_DATABASE_NAME
    deadline = time.monotonic() + _STATUS_SQLITE_SECONDS
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            return
        with readonly_sqlite_connection(path, blocking=False, deadline=deadline, stable_wal_snapshot=True) as connection:
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                connection.execute("BEGIN")
                residual = read_unsupervised_residual(connection)
            finally:
                connection.set_progress_handler(None, 0)
                connection.rollback()
    except (OSError, sqlite3.Error, ValueError) as exc:
        error = runtime_error_report(exc, context="cli.status.capacity_residual.read")
        coverage["capacity_residual_unsupervised"] = _status_load_issue(
            "STATUS_CAPACITY_RESIDUAL_UNAVAILABLE", error, facts={"source": str(path)},
        )
        return
    if residual["active_runs"]:
        coverage["capacity_residual_unsupervised"] = snapshot_issue(
            "partial", "CAPACITY_RESIDUAL_UNSUPERVISED",
            "这些运行暂时没有新的执行记录。证据不足，当前不会自动释放这些名额。",
            facts=residual,
        )


def _board_items(rows):
    items = []
    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) for key in ("id", "status", "verification_status", "goal")
        ):
            continue
        item = dict(row)
        for key in ("updated_at", "seconds_since_progress"):
            try:
                value = float(item.get(key, 0))
            except (ValueError, TypeError, OverflowError):
                value = 0
            item[key] = value if math.isfinite(value) else 0
        items.append(SimpleNamespace(**item))
    return items


def _gateway_build_identity(state, running):
    unknown = dict.fromkeys(("version", "git_sha", "runtime_prefix"), "unknown")
    if not running or not running.pid:
        return {**unknown, "status": "unavailable", "reason": "gateway_not_running"}
    if not state:
        return {**unknown, "status": "unavailable", "reason": "gateway_state_unavailable"}
    if state.get("pid") != running.pid:
        return {**unknown, "status": "unavailable", "reason": "gateway_pid_mismatch"}
    observed = complete_process_identity(running.process_identity)
    published = complete_process_identity(state.get("process_identity"))
    if observed is None or published != observed:
        return {**unknown, "status": "unavailable", "reason": "gateway_generation_unverified"}
    identity = state.get("build_identity")
    if not isinstance(identity, dict):
        return {**unknown, "status": "unknown", "reason": "server_build_identity_unavailable"}
    values = {key: value if isinstance(value := identity.get(key), str) and 0 < len(value) <= 4096 else fallback
              for key, fallback in unknown.items()}
    return {**values, "status": "available", "source": "gateway_state"}


def _state_count(state, key):
    try:
        return max(0, int(state.get(key) or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def _gateway_published_status(record, running, state, heartbeat, coverage):
    # 用同一本地 readiness 裁决每份有界快照是否属于当前进程，随后才消费字段。
    if not running.pid:
        if running.load_error or "gateway_pid" in coverage:
            return "unknown", {}, {}
        status = state.get("status")
        if isinstance(status, str) and status not in ("running", "starting") and status:
            return status, state, {}
        return "stopped", {}, {}

    from ..agent.gateway_parts.status_rendering import gateway_snapshot_readiness

    def accepts(payload, source, observation):
        if observation.source == source:
            return payload
        if payload:
            coverage[f"gateway_{source}"] = _status_load_issue(
                "STATUS_GATEWAY_GENERATION_UNVERIFIED",
                facts={"reason": "record_not_current", "expected_pid": running.pid},
            )
        return {}

    state_only = gateway_snapshot_readiness(record, state, {}, pid_observation=running)
    heartbeat_only = gateway_snapshot_readiness(record, {}, heartbeat, pid_observation=running)
    accepted_state = accepts(state, "state", state_only)
    accepted_heartbeat = accepts(heartbeat, "heartbeat", heartbeat_only)
    authority = gateway_snapshot_readiness(record, accepted_state, accepted_heartbeat, pid_observation=running)
    if not authority.source:
        coverage["gateway_phase"] = _status_load_issue(
            "STATUS_GATEWAY_PHASE_UNAVAILABLE",
            facts={"reason": "no_current_generation_record", "expected_pid": running.pid},
        )
    return authority.status or authority.state, accepted_state, accepted_heartbeat


@dataclass(frozen=True)
class GatewayStatusSnapshot:
    record: dict
    running: RunningPidReport
    state: dict
    heartbeat: dict
    raw_state: dict
    raw_heartbeat: dict
    phase: str
    state_error: dict | None
    heartbeat_error: dict | None
    coverage: dict


def read_gateway_status_snapshot(paths) -> GatewayStatusSnapshot:
    """为本地状态命令提供已核验同代的 Gateway 状态和心跳。"""
    coverage = {}
    record, running = _gateway_process(paths, coverage)
    raw_state, state_error = read_status_object(paths.state, "cli.status.gateway_state.read")
    raw_heartbeat, heartbeat_error = read_status_object(paths.heartbeat, "cli.status.gateway_heartbeat.read")
    if state_error:
        coverage["gateway_state"] = _status_load_issue("STATUS_GATEWAY_STATE_UNAVAILABLE", state_error)
    if heartbeat_error:
        coverage["gateway_heartbeat"] = _status_load_issue("STATUS_GATEWAY_HEARTBEAT_UNAVAILABLE", heartbeat_error)
    phase, state, heartbeat = _gateway_published_status(record, running, raw_state, raw_heartbeat, coverage)
    return GatewayStatusSnapshot(
        record, running, state, heartbeat, raw_state, raw_heartbeat, phase, state_error, heartbeat_error, coverage
    )


def cmd_status(args) -> int:
    from ..agent.gateway_parts.status_rendering import GATEWAY_STALE_SECONDS
    from .common import int_arg_or_default, make_lightweight_cli_agent_context
    from .local_status_payload import (
        GatewayStatusRequest,
        StatusPayloadContext,
        build_status_payload,
        build_status_suggestions,
        resolve_gateway_status,
    )

    agent = make_lightweight_cli_agent_context(args)
    paths = gateway_paths(agent)
    requested_limit = int_arg_or_default(args, "limit", 5)
    limit = max(0, min(requested_limit, _STATUS_ITEM_LIMIT))
    coverage = {
        "active_work": snapshot_issue(
            "unavailable", "STATUS_ACTIVE_WORK_SNAPSHOT_UNAVAILABLE",
            "在现有会话执行 /status，查看该会话实际进行中的任务。",
        ),
        "shared_progress": snapshot_issue(
            "unavailable", "STATUS_SHARED_PROGRESS_SNAPSHOT_UNAVAILABLE",
            "在现有会话查看任务详情，或显式运行 my-agent subagents-board。",
        ),
    }
    if requested_limit > _STATUS_ITEM_LIMIT:
        coverage["limit"] = snapshot_issue(
            "partial", "STATUS_ITEM_LIMIT_CAPPED", "使用对应的分页诊断命令查看更多项目。",
            facts={"requested": requested_limit, "applied": limit},
        )

    gateway = read_gateway_status_snapshot(paths)
    coverage.update(gateway.coverage)
    pid = gateway.running.pid
    alive = pid is not None
    gateway_status, age = resolve_gateway_status(
        GatewayStatusRequest(alive, {"status": gateway.phase}, gateway.heartbeat, GATEWAY_STALE_SECONDS, time.time())
    )
    active_counts, archive_counts = read_gateway_status_counts(paths, coverage)
    stats, timeline = _local_store_status(agent, limit, coverage)
    board = _subagent_board(agent, limit, coverage)
    _capacity_residual(agent, coverage)
    state = gateway.state
    identity = _gateway_build_identity(state, gateway.running)
    unidentified = _state_count(state, "unidentified_stale_attempts")
    surviving = _state_count(state, "surviving_background_sessions")
    payload = build_status_payload(StatusPayloadContext(
        agent, paths, stats, board, timeline, pid, alive, gateway_status, age,
        None, active_counts, archive_counts, gateway.state_error, gateway.heartbeat_error,
        unidentified_stale_attempts=unidentified, surviving_background_sessions=surviving,
        http_capacity=state.get("http_capacity") if alive else None,
    ))
    if not alive and state.get("background_session_scan_deferred") is True:
        payload["gateway"]["surviving_background_sessions"] = None
        coverage["background_sessions"] = snapshot_issue(
            "unavailable", "BACKGROUND_SESSION_SCAN_DEFERRED",
            "停机未完成后台进程盘点，数量未知。已登记的进程不会随网关停止。",
        )
    payload["gateway"]["build_identity"] = identity
    from ..agent.user_space.storage_control import status, status_line

    home = getattr(agent, "home_paths", None)
    payload["storage_activation"] = status(getattr(home, "root", None), owner=getattr(home, "owner_id", "local/main"))
    payload["coverage"] = coverage
    payload["suggestions"] = build_status_suggestions(payload)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        from .local_status_view import StatusPrintContext, print_status_human

        print_status_human(StatusPrintContext(
            agent, paths, stats, board, timeline, gateway_status, pid, alive, age, None,
            active_counts, archive_counts, payload["suggestions"], gateway.state_error, gateway.heartbeat_error,
            unidentified_stale_attempts=unidentified, surviving_background_sessions=surviving,
            gateway_build_identity=identity, coverage=coverage,
        ))
        print(status_line(payload["storage_activation"]))
        from .local_delivery_status import format_host_discard_status

        for line in format_host_discard_status(payload["host_delivery_discards"], include_unmeasured=True):
            print(line)
    return 0
