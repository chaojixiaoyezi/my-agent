# LLM: 管理入口只解析轻上下文；自举隔离外来同名包根，子进程使用安全cwd与PYTHONSAFEPATH，原执行责任不变。
# 模块用途: 管理Gateway生命周期和安全代码路径，不部署或切换用户代码。


from __future__ import annotations

"""LLM: 原auth.configuration是唯一认证构造/部署门，启动恢复前先校验；角色和凭据不在CLI复制。

模块用途: 维护公开Gateway命令及原生命周期，不把漏middleware或不安全单机配置当多用户部署。

Public gateway command implementation.

Gateway process commands live in this module directly so CLI registration,
tests, and runtime entrypoints all target the same command surface.
"""

import argparse
import faulthandler
import gc
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import sysconfig
import threading
import time
import traceback
from collections.abc import Callable
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from ..agent.auth.configuration import (
    AuthConfigurationError,
    validate_configured_gateway_auth,
)
from ..agent.auth.configuration import (
    build_gateway_auth_middleware as _build_gateway_auth_middleware,
)
from ..agent.common.process_spawn import spawn_popen
from ..agent.conversation.background_shutdown import SHUTDOWN_WAIT_SECONDS
from ..agent.gateway_parts import (
    GatewayPaths,
    gateway_paths,
    gateway_request_counts,
    gateway_running,
    hang_diagnostics,
    is_pid_alive,
    tail_lines,
    terminate_pid,
    wait_for_gateway_running,
    wait_for_pid_exit,
)
from ..agent.gateway_parts import (
    write_json_file as write_json_file,
)
from ..agent.gateway_parts.background_resource_report import (
    DEFAULT_BACKGROUND_STOP_TIMEOUT_SECONDS,
    background_store_root,
    begin_gateway_mcp_drain,
    freeze_settled_leftover_processes,
    gateway_memory_tracing,
    list_running_background_processes,
    open_gateway_mcp_pool,
    stop_background_processes,
)
from ..agent.gateway_parts.daemon_control import (
    build_process_identity,
    get_running_pid,
    read_pid_record,
    remove_gateway_stop_request_if_owned,
    remove_pid_file_if_owned,
    seed_gateway_pid_record,
    stop_request_targets_process,
    write_pid_record,
    write_targeted_gateway_stop_request,
)
from ..agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
    GatewayLocalCredentialRequired,
    prepare_local_client_credential,
    start_http_server,
)
from ..agent.gateway_parts.io import (
    gateway_terminal_cleanup_scope,
    read_json_file,
    read_json_file_report,
    update_json_file_atomic,
    write_json_file_atomic,
)
from ..agent.gateway_parts.recovery import (
    ProcessingRecoveryScan,
    _ensure_recovery_dirs,
    _non_negative_int,
    _RecoveryContext,
    recover_gateway_processing_slice,
)
from ..agent.gateway_parts.request_worker import AdmissionLimits
from ..agent.gateway_parts.restart_service import _POLL_SECONDS as _RESTART_POLL_SECONDS
from ..agent.gateway_parts.restart_service import (
    measure_restart_startup,
    restart_startup_timing,
    update_checkpoint_requested,
)
from ..agent.gateway_parts.standalone_lifecycle import record_standalone_stop_observation
from ..agent.gateway_parts.standalone_stop_writer import (
    recheck_stop_inventory,
    record_standalone_stop,
)

# LLM: 就绪判据只有一份实现，位于 agent.gateway_parts.status_rendering：state/heartbeat 任一匹配 PID、
#   且记录属于本次 spawn 的那一代（not_before − 容差）、且 status=running 才算就绪。这里只导入转发，
#   禁止在本文件或任何调用方再写第二套"PID 活就算好"的判断。
from ..agent.gateway_parts.status_rendering import (
    _gateway_ready_for_pid,
    _record_is_current_generation,
    render_drain_progress,
    wait_for_gateway_readiness,
)
from ..agent.runtime_errors import runtime_error_report
from ..agent.settings.capability_config_reload import deployment_approval_migration_diagnostics
from ..agent.settings.config import AgentConfig
from ..agent.settings.config_io import format_config_parse_diagnostic
from .common import ROOT, make_agent, make_lightweight_cli_agent_context
from .gateway_host_guard import mark_hosting_gateway_process, refuse_stopping_hosting_gateway
from .gateway_loops import (
    _gateway_background_main_loop,
    _gateway_heartbeat_loop,
    _gateway_request_loop,
    _print_gateway_loop_error,
    _report_processing_recovery_failures,
    _write_gateway_heartbeat,
)
from .gateway_restart_handover import (
    announce_restart_completed,
    drain_for_requested_restart,
    finalize_restart_cleanup,
    hand_over_to_successor,
    safe_restart_from_cli,
    take_restart_marker,
    wait_for_predecessor_exit,
)
from .gateway_service import (
    install_service,
    uninstall_service,
)
from .gateway_status_command import (  # noqa: F401  # RF-W6：兼容旧导入路径
    _gateway_state_detail_for_display,
    _gateway_state_status_for_display,
    run_gateway_status,
)
from .models import (
    GatewayRunCleanupRequest,
    GatewayRunContext,
    GatewayStartOptions,
    GatewayStartupRecovery,
    GatewayThreadsRequest,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_UNSET_RESTART_MARKER = object()


# LLM: Gateway启动前的进程级调度提示，不改变业务预算/线程顺序；不支持此API时继续原流程，联测两入口。
# 函数用途: 仅在 GIL 开启时调到 1ms，无 GIL 的解释器不修改此调度提示。
def _tune_gateway_gil_switch_interval() -> None:
    if not getattr(sys, "_is_gil_enabled", lambda: True)():
        return
    try:
        sys.setswitchinterval(0.001)
    except (AttributeError, ValueError):
        pass


# LLM: 只观察当前解释器状态；不启停 GIL、不改变配置或把构建能力当成运行态。
# 函数用途: 记录指定生命周期阶段的 GIL 运行态与 free-threaded 构建标志。
def _record_gil_state(stage: str) -> None:
    enabled = bool(getattr(sys, "_is_gil_enabled", lambda: True)())
    disabled_build = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    logging.getLogger(__name__).info(
        "gateway GIL state stage=%s enabled=%s free_threaded_build=%s",
        stage, enabled, disabled_build,
        extra={"gil_stage": stage, "gil_enabled": enabled, "gil_disabled_build": disabled_build},
    )


# LLM: select.select 已清零（S0-2）之后才能抬高 NOFILE；setrlimit 失败只记原因并逐级回退，绝不阻断启动。
# 函数用途: 启动时测一次宿主容量（CPU/内存/NOFILE）并提升 NOFILE 软限，结果写日志，/status 读同一份画像。
def _initialize_capacity_profile() -> None:
    from ..agent.common.capacity_profile import initialize_capacity_profile

    profile = initialize_capacity_profile()
    nofile = profile["inputs"]["nofile"]
    facts = (profile["inputs"]["cpu"]["value"], profile["inputs"]["memory"]["bytes"],
             nofile.get("before"), nofile.get("effective"), nofile.get("usable"), nofile.get("reason"))
    logging.getLogger(__name__).info(
        "gateway capacity profile cpus=%s memory_bytes=%s nofile=%s->%s usable=%s reason=%s", *facts,
        extra={"capacity_profile": profile},
    )
    # 默认日志级别会滤掉 INFO；与 [gateway-run] 一样直接写一行状态，保证启动日志里总能看到。
    print("[gateway-capacity-profile] cpus=%s memory_bytes=%s nofile=%s->%s usable=%s reason=%s" % facts, flush=True)


# LLM: S3-6：容量画像就绪之后一次性生效 SQLite 上限，现值为下限；运行时 SQLite 未修 WAL-reset 时连接上限保持现值。
#   60TUI-W1：冻结配置在场时把 sqlite_connections_per_db 的生效值（auto 或运维显式值，已受 FD 预算截断）交给账本。
# 函数用途: 按容量画像与冻结配置设置本进程的 SQLite 连接、缓存与 FD 预留上限，写日志并打一行启动状态。
def _apply_sqlite_capacity_limits(config=None) -> None:
    import sqlite3

    from ..agent.common.capacity_profile import capacity_profile_status
    from ..agent.common.runtime_manifest import sqlite_wal_reset_fixed
    from ..agent.io.sqlite_pool import apply_sqlite_capacity_profile

    derived = (capacity_profile_status() or {}).get("derived") or {}
    per_db = getattr(config, "sqlite_connections_per_db", None)
    limits = apply_sqlite_capacity_profile(derived, wal_reset_fixed=sqlite_wal_reset_fixed(sqlite3.sqlite_version_info),
                                           per_db=per_db if type(per_db) is int else None)
    facts = tuple(limits[key] for key in ("per_db", "per_process", "cache_per_db", "cache_per_process", "fd_reserve"))
    facts += (",".join(limits["reasons"]) or "-",)
    logging.getLogger(__name__).info(
        "gateway sqlite limits per_db=%s per_process=%s cache_per_db=%s cache_per_process=%s fd_reserve=%s reasons=%s",
        *facts, extra={"sqlite_limits": limits},
    )
    print("[gateway-sqlite-limits] per_db=%s per_process=%s cache_per_db=%s cache_per_process=%s fd_reserve=%s "
          "reasons=%s" % facts, flush=True)


# LLM: S4-1g：容量画像就绪之后、建池用工之前设一次；画像缺这一项时保持 0（原行为：空闲工位全部按时退役）。
# 函数用途: 按容量画像设定持久线程池默认的核心常驻线程数（min(池上限, C) 中的 C）。
def _apply_core_resident_threads() -> None:
    from ..agent.common.capacity_profile import capacity_profile_status
    from ..agent.concurrency.daemon_executor import apply_core_resident_threads

    derived = (capacity_profile_status() or {}).get("derived") or {}
    apply_core_resident_threads(int((derived.get("core_resident_threads") or {}).get("value") or 0))


# LLM: S5-A：冻结配置已在画像就绪后构造，§2.2 键已归一；这里只把逐键 requested/effective/reason 记进画像（/status，
#   applied 置 True），并按画像设定 owner 构造槽（S5-7）。写日志并打一行启动状态，不改任何配置值。
#   S5-9：同一时刻武装新工作内存准入闸（有效内存取画像，requested 取已归一的全局在途上限）。
# 函数用途: 记录本进程容量键的实际取值，生效 owner 构造槽并武装内存准入闸。
def _apply_capacity_auto(config) -> None:
    from ..agent.common.capacity_profile import record_config_capacity
    from ..agent.common.memory_headroom import arm_memory_admission_gate
    from ..agent.owner_scoped_pool import apply_owner_construction_slots

    keys = record_config_capacity(config)
    slots = apply_owner_construction_slots()
    arm_memory_admission_gate(config)
    facts = " ".join(f"{key}={record['effective']}({record['source']}:{record['reason']})" for key, record in keys.items())
    logging.getLogger(__name__).info("gateway capacity auto %s owner_construction_slots=%s", facts, slots,
                                     extra={"capacity_keys": keys})
    print(f"[gateway-capacity-auto] {facts} owner_construction_slots={slots}", flush=True)


# LLM: S0-5 常开计量只在 Gateway 进程安装：GC 停顿回调与线程出生计数；两者都幂等，只计量不改行为。
# 函数用途: 安装 /status health 段依赖的进程级计量。
def _install_health_meters() -> None:
    from ..agent.observability import gc_pause_meter, health_metrics

    gc_pause_meter.install()
    health_metrics.install_thread_start_counter()


# LLM: 启动时只记录一次运行时清单；有告警码（如 SQLite 处在 WAL-reset 缺陷范围内）时升级为 warning，不阻断启动。
# 函数用途: 把解释器与 SQLite 清单写进启动日志，供升级前后对照与告警检索。
def _record_runtime_manifest() -> None:
    from ..agent.common.runtime_manifest import runtime_manifest_status

    manifest = runtime_manifest_status()
    level = logging.WARNING if manifest["warnings"] else logging.INFO
    facts = (manifest["python"]["version"], manifest["sqlite"]["version"], ",".join(manifest["warnings"]) or "none")
    logging.getLogger(__name__).log(
        level, "gateway runtime manifest python=%s sqlite=%s warnings=%s", *facts,
        extra={"runtime_manifest": manifest},
    )
    # 无告警时是 INFO，默认会被滤掉；同样写一行状态，升级前后都能在启动日志里对照。
    print("[gateway-runtime-manifest] python=%s sqlite=%s warnings=%s" % facts, flush=True)


@dataclass(frozen=True)
class _GatewayRunBuildRequest:
    agent: object
    paths: GatewayPaths
    args: argparse.Namespace


@dataclass(frozen=True)
class _GatewayServiceTermination:
    status: str
    kind: str
    reason: str
    summary: str
    exit_code: int
    details: dict[str, object] | None = None


def _gateway_start_options_from_args(args, *, workspace_root: str | Path = "") -> GatewayStartOptions:
    return GatewayStartOptions(
        config=Path(args.config),
        workspace_root=str(workspace_root or ""),
    )


# 保存本代 Gateway 的进程身份和日志起点。
def _gateway_run_context_from_args(request: _GatewayRunBuildRequest) -> GatewayRunContext:
    args = request.args
    return GatewayRunContext(
        agent=request.agent,
        paths=request.paths,
        config_path=Path(args.config),
        log_start_offset_bytes=_gateway_log_size(request.paths.log),
        process_identity=build_process_identity(),
        process_started_at=time.time(),
        startup_recovery=GatewayStartupRecovery(ProcessingRecoveryScan()),
    )


# LLM: 当前生命周期日志起点必须在同一个 Gateway 进程内按字节记录；诊断工具只能
#   以它区分旧进程遗留噪声和本次运行新增噪声，读取失败按 0 明示降级。
# 函数用途: 记录 Gateway 进入运行阶段时日志已有大小，供后续只检查本次生命周期。
def _gateway_log_size(path: Path) -> int:
    try:
        return max(0, int(path.stat().st_size))
    except OSError:
        return 0


# LLM: This is the canonical state-file projection for one live Gateway lifecycle. Keep endpoint,
# config/model identity and log boundary here so CLI, HTTP and model tools read the same facts.
def _http_capacity(request: GatewayThreadsRequest) -> dict:
    server = request.http_server
    if server is not None and server.server is not None:
        return server.server.effective_capacity()
    return {}


def _build_run_state(request: GatewayThreadsRequest, pid: int, status: str = "running") -> dict:
    from ..agent.common.build_identity import get_build_identity
    context = request.context
    paths = context.paths
    agent = context.agent
    config = agent.config
    limits = AdmissionLimits.from_config(config)
    startup = getattr(context, "startup_recovery", None)
    return {
        "status": status,
        "pid": pid,
        "gateway_workspace": str(paths.root),
        "subagent_workspace": str(agent.subagents.workspace) if agent is not None else "",
        "task_continuation": "owner_scoped_event_driven",
        "requeued_requests": request.requeued,
        "failed_processing_requests": request.failed,
        **({"processing_recovery_pending": True} if startup is not None and startup.pending else {}),
        "user_inflight_limit": limits.user_inflight,
        "global_inflight_limit": limits.global_inflight,
        "config_path": str(context.config_path),
        "model_name": str(getattr(config, "model_name", "") or ""),
        "http_bind_host": str(
            getattr(config, "gateway_bind_host", "127.0.0.1") or "127.0.0.1"
        ),
        "http_port": request.http_port,
        "http_capacity": _http_capacity(request),
        "log_start_offset_bytes": max(0, int(context.log_start_offset_bytes or 0)),
        "process_identity": dict(context.process_identity or {}),
        "started_at": float(context.process_started_at or time.time()),
        # 客户端用它判断自己是否与 Gateway 同一安装；只写 sys.prefix 这一结构化事实，不写版本文案。
        "runtime_prefix": sys.prefix,
        "build_identity": get_build_identity(),
    }



def _clear_gateway_stop_request(paths) -> None:
    try:
        paths.stop_request.unlink()
    except OSError:
        pass


# LLM: CLI start/restart writes the same target-bound stop contract as HTTP, supervisor, and
# signals. Never restore a presence-only marker that can terminate the successor process.
# 函数用途: 向指定的当前 Gateway 进程写入一份不会串到下次启动的停止请求。
def _write_gateway_stop_request(
    paths: GatewayPaths,
    *,
    reason: str,
    target_pid: int | None = None,
) -> dict[str, object] | None:
    return write_targeted_gateway_stop_request(
        paths.pid,
        paths.stop_request,
        reason=reason,
        target_pid=target_pid,
        source="gateway_cli",
    )


def _gateway_start_command(options: GatewayStartOptions) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "agent_py_agent",
        "--config",
        str(options.config.expanduser().resolve()),
        "gateway",
        "run",
    ]
    if options.workspace_root:
        command.extend(["--workspace-root", str(Path(options.workspace_root).expanduser().resolve())])
    return command


def _gateway_popen_options() -> tuple[int, bool]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return flags, False
    return 0, True


# LLM: 只影响新Gateway子进程；复制环境不污染父进程，cwd锁到原状态根，不从调用者源码目录抢先导入。
# 函数用途: 用安全Python搜索路径拉起后台Gateway，日志和原进程组配置保持。
def _spawn_gateway_process(paths, command: list[str], *, cwd: Path):
    from ..agent.common.runtime_manifest import (
        apply_gateway_allocator_defaults,
        strip_free_threaded_tracemalloc,
    )

    creationflags, start_new_session = _gateway_popen_options()
    environment = strip_free_threaded_tracemalloc(
        {**os.environ, "PYTHONSAFEPATH": "1", "MY_AGENT_DAEMON_LOG_PATH": str(paths.log)})
    apply_gateway_allocator_defaults(environment)
    with paths.log.open("ab") as log_file:
        return spawn_popen(
            command,
            cwd=paths.root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )


def _write_gateway_start_files(paths, *, pid: int, command: list[str], spawned_at: float) -> None:
    seed_gateway_pid_record(paths.pid, build_process_identity(pid), command, spawned_at)


# LLM: cmd_gateway_start 的就绪等待复用唯一权威：子进程存活事实来自 spawn 方 poll()，代际下界是本函数
#   记录的时刻。预算、发布顺序与返回语义不变——就绪 True，子进程先死或超时 False（cmd_gateway_start
#   统一映射成退出码 2）；具体失败分型由 status_rendering 的 state/reason 提供。
# 函数用途: 在给定秒数内等待本次 spawn 的子进程真正发布 running 记录。
def _wait_for_gateway_start_ready(paths: GatewayPaths, process, *, timeout: float, spawned_at: float = 0.0) -> bool:
    outcome = wait_for_gateway_readiness(
        paths,
        timeout,
        process=process,
        not_before=spawned_at,
    )
    return outcome.ready


# LLM: 就绪预算必须可被调用方显式加长：默认 3 秒对冷启动（大 owner home、索引重建、排水刚结束）
# 太短，会让"进程其实正在起来"被报成启动失败（exit 2）。显式值优先于配置默认值，配置默认值
# 优先于内置 3 秒；这里只决定等多久，不改变就绪判据本身。
# 函数用途: 解析本次 gateway start/restart 的就绪等待预算秒数。
def _gateway_ready_budget_seconds(agent: object, requested: object) -> float:
    config = getattr(agent, "config", None)
    fallback = float(getattr(config, "gateway_ready_timeout_seconds", 3) or 3)
    try:
        explicit = float(requested) if requested is not None else 0.0
    except (TypeError, ValueError):
        explicit = 0.0
    return explicit if explicit > 0 else fallback


# LLM: Ordinary CLI attempts are reconciled by the long-lived Gateway before workers start. This
# preserves the process-death proof in RuntimeRepository while keeping status and TUI startup pure.
# 函数用途: Gateway 启动时收敛已证实宿主死亡的普通 run attempt，返回结构化数量和错误。
def _recover_gateway_stale_attempts(agent: object) -> dict[str, object]:
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    recover = getattr(repo, "recover_stale_attempts", None)
    if not callable(recover):
        return {"run_ids": [], "count": 0, "error": None, "unidentified": []}
    try:
        run_ids = [str(item) for item in (recover() or []) if str(item)]
    except Exception as exc:  # noqa: BLE001 Gateway 仍需启动并暴露结构化恢复错误
        return {
            "run_ids": [],
            "count": 0,
            "error": runtime_error_report(exc, context="gateway.startup.stale_attempts"),
            "unidentified": [],
        }
    return {"run_ids": run_ids, "count": len(run_ids), "error": None, "unidentified": _unidentified_stale_attempts(repo)}


# LLM: 只读事实：没有 runner 身份的悬挂运行轮无法被自动判死，也不能静默留着；启动时把它们的 run_id 列出来写进状态与事件，
#   由 `my-agent runtime settle-unidentified` 这类显式结构化命令结清。读取失败按空列表，不影响启动。
# 函数用途: 列出启动时仍无法证实死活的悬挂运行轮编号。
def _unidentified_stale_attempts(repo: object) -> list[str]:
    lister = getattr(repo, "unidentified_stale_attempts", None)
    if not callable(lister):
        return []
    try:
        return [str(item.get("run_id") or item.get("agent_run_id") or "") for item in (lister() or []) if isinstance(item, dict)]
    except Exception:  # noqa: BLE001 启动路径只暴露事实，不因只读查询失败而中断
        return []


# LLM: setup先拒绝重叠活代再恢复持久请求；starting沿原路径原子发布，原安全重启标记仍先于恢复消费。
# 函数用途: 先阻止两个 Gateway 重叠运行，再创建目录、调和崩溃遗留（安全重启接班时立即续跑）并写入 starting 状态。
def _cmd_gateway_run_setup(agent, paths, *, context=None, restart_marker=_UNSET_RESTART_MARKER):
    pid = os.getpid()
    existing_pid = get_running_pid(paths.pid)
    if existing_pid and existing_pid != pid:
        raise RuntimeError(f"gateway already running pid={existing_pid}")
    _ensure_recovery_dirs(paths)
    restart_marker = take_restart_marker(paths) if restart_marker is _UNSET_RESTART_MARKER else restart_marker
    if restart_marker and (restart_marker.get("cleanup_result") or {}).get("status") == "safe_background_handoff":
        from ..agent.conversation.background_restart_recovery import recover_background_handoff
        from ..agent.gateway_parts.restart_service import consume_restart_marker

        # 接班恢复成功前保留原标记。未结清时不能先让通用死亡恢复把运行标为 unknown。
        with measure_restart_startup("epoch_transfer"):
            resume = recover_background_handoff(agent, restart_marker)
            if resume["rejected"]:
                logging.getLogger(__name__).warning(
                    "GATEWAY_BACKGROUND_HANDOFF_REJECTED request_id=%.96r count=%d reasons=%s",
                    restart_marker.get("request_id"), len(resume["rejected"]),
                    sorted({item["reason"] for item in resume["rejected"]}),
                )
            if consume_restart_marker(paths, old_pid_alive=is_pid_alive, expected_marker=restart_marker) is None:
                raise RuntimeError("后台交接标记变更，未启动通用恢复。请核对本次接班标记和原 Gateway 进程。")
    checkpoint = bool(restart_marker and update_checkpoint_requested(restart_marker))
    startup = getattr(context, "startup_recovery", None)
    scan = startup.scan if startup is not None else ProcessingRecoveryScan()
    config = agent.config
    planned_restart = restart_marker is not None
    notices = {} if checkpoint else None

    def processing_page():
        with measure_restart_startup("request_continuation"):
            return recover_gateway_processing_slice(
                paths, scan, _RecoveryContext(
                    time.time(), _non_negative_int(config.gateway_request_max_attempts, default=1),
                    max(1, int(config.gateway_processing_timeout_seconds or 1)), True, agent, None,
                    planned_restart=planned_restart, update_notices=notices,
                ),
                limit=getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries),
                slice_ms=getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms),
            )

    try:
        if checkpoint:
            from ..agent.conversation.background_restart_recovery import check_update_predecessor

            check_update_predecessor(restart_marker)
        report = processing_page()
        if checkpoint:
            # 正常宿主只做首个用户页，其余沿原游标交给恢复车道，不按后台引用数量追加启动工作。
            if startup is None and scan.more:
                _finish_uncoordinated_user_pages(agent, scan, processing_page, report)
            _resume_update_checkpoint(agent, paths, restart_marker)
    except BaseException:
        scan.close()
        raise
    finally:
        if startup is None:
            scan.close()
    _report_processing_recovery_failures(report.load_errors)
    recovery = report.summary
    if startup is not None:
        startup.planned_restart = planned_restart
        startup.pending = scan.more
        startup.requeued = recovery["requeued"]
        startup.failed = recovery["failed"]
    requeued = recovery["requeued"]
    attempt_recovery = _recover_gateway_stale_attempts(agent)
    from ..agent.gateway_parts.gateway_state_bounds import fit_or_refuse

    # GW-18/C1：starting 也是新状态，携带的完成标记 cleanup_result 先投影并按写预算核对；拒写时不写 PID 与 state。
    starting = fit_or_refuse({
        "status": "starting",
        "pid": pid,
        "gateway_workspace": str(paths.root),
        "subagent_workspace": str(agent.subagents.workspace),
        "requeued_requests": requeued,
        "failed_processing_requests": recovery["failed"],
        **({"processing_recovery_pending": True} if startup is not None and startup.pending else {}),
        "recovered_stale_attempts": attempt_recovery["count"],
        "stale_attempt_recovery_error": attempt_recovery["error"],
        "unidentified_stale_attempts": len(attempt_recovery["unidentified"]),
        "started_at": context.process_started_at if context is not None else time.time(),
        "process_identity": dict(context.process_identity) if context is not None else build_process_identity(),
        **_restart_state_fields(restart_marker),
    })
    write_pid_record(paths.pid, process_identity=starting["process_identity"], started_at=starting["started_at"])
    write_json_file_atomic(paths.state, starting)
    print(f"[gateway-run] status=starting pid={pid}", flush=True)
    return requeued, pid


def _finish_uncoordinated_user_pages(agent, scan, processing_page, report):
    """没有后续车道时才同步走完首轮游标。持续忙项超过就绪预算则保留交接标记。"""
    budget = _gateway_ready_budget_seconds(agent, None)
    stalled_until = time.monotonic() + budget
    while scan.more:
        delay = scan.confirmation_delay()
        if delay:
            time.sleep(min(delay, max(0.0, stalled_until - time.monotonic())))
        if time.monotonic() >= stalled_until:
            raise TimeoutError("用户回合恢复持续未推进，已保留更新交接标记。请核对处理目录的可用性后重试。")
        extra = processing_page()
        report.load_errors.extend(extra.load_errors)
        for key, count in extra.summary.items():
            report.summary[key] += count
        if any(count for key, count in extra.summary.items() if key != "checked"):
            stalled_until = time.monotonic() + budget
        elif scan.more and scan.confirmation_delay() is None:
            # 普通忙项不带确认退避，不在启动线程连续抢同一把文件锁。
            time.sleep(min(0.01, max(0.0, stalled_until - time.monotonic())))


def _resume_update_checkpoint(agent, paths, marker):
    # Original wake/attempt proofs must be consumed before the generic dead-run sweep.
    # Process the first user page first, then due runs before ordinary background work.
    from ..agent.conversation.background_restart_recovery import recover_update_pages
    from ..agent.gateway_parts.restart_service import consume_restart_marker

    limit = getattr(agent.config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries)
    with measure_restart_startup("epoch_transfer"):
        for page in recover_update_pages(agent, marker, limit=limit):
            if page["rejected"]:
                logging.getLogger(__name__).warning(
                    "gateway_update_recovery_deferred request_id=%.96r count=%d reasons=%s",
                    marker["request_id"], len(page["rejected"]),
                    sorted({item["reason"] for item in page["rejected"]}),
                )
        if consume_restart_marker(paths, old_pid_alive=is_pid_alive, expected_marker=marker) is None:
            raise RuntimeError("更新停机交接标记已变更，未启动通用恢复。")


# LLM: 仅运输原重启请求和最终cleanup，不以投影生成新的代次或执行许可。
# 函数用途: 在starting/running回执里保留同一份接班裁决。
def _restart_state_fields(marker) -> dict:
    if not marker:
        return {}
    return {"restart_request_id": str(marker.get("request_id") or ""),
        **({"restart_receipt": marker["restart_receipt"]} if marker.get("restart_receipt") else {}),
        "cleanup_result": dict(marker.get("cleanup_result") or {}),
        "forced_after_drain_timeout": bool(marker.get("forced_after_drain_timeout")),
        "unresolved_operation_refs": list(marker.get("unresolved_operation_refs") or [])}


class _GatewayHostStop(threading.Event):
    """携带本代停机方式以及原派发器提供的前台未结证明。"""

    def __init__(self) -> None:
        super().__init__()
        self.cancel_active = True
        self.planned_handover = False
        self.pending_http_stop: threading.Thread | None = None
        self.natural_drain_deadline: float | None = None
        self.cleanup_deadline: float | None = None
        self.update_deadline: float | None = None
        self._drain_escalated = False
        self._drain_escalation: Callable[[], None] | None = None
        self._dispatch_stop_lock = threading.Lock()
        self._dispatch_stop_callbacks: dict[object, Callable[[], None]] = {}
        self._snapshot_lock = threading.Lock()
        self._foreground_snapshot: Callable[[], list[dict[str, object]]] | None = None

    def begin(self, *, cancel_active: bool) -> None:
        self.cancel_active = cancel_active
        self.set()

    def subscribe_dispatch_stop(self, wake: Callable[[], None]) -> Callable[[], None]:
        """订阅当前宿主的停止；已停止时立即唤醒，释放函数可重复调用。"""
        token = object()
        with self._dispatch_stop_lock:
            already_stopped = self.is_set()
            if not already_stopped:
                self._dispatch_stop_callbacks[token] = wake
        if already_stopped:
            self._wake_dispatch_waiter(wake)

        def unsubscribe() -> None:
            with self._dispatch_stop_lock:
                self._dispatch_stop_callbacks.pop(token, None)

        return unsubscribe

    # S5-2a：事件中心等待按 subscribe_wake 协议订阅停止唤醒（与 WakeableEvent 同语义），派发循环在信号上等待时停机即醒。
    subscribe_wake = subscribe_dispatch_stop

    def set(self) -> None:
        with self._dispatch_stop_lock:
            super().set()
            callbacks = tuple(self._dispatch_stop_callbacks.values())
            self._dispatch_stop_callbacks.clear()
        for wake in callbacks:
            self._wake_dispatch_waiter(wake)

    @staticmethod
    def _wake_dispatch_waiter(wake: Callable[[], None]) -> None:
        try:
            wake()
        except Exception as exc:  # noqa: BLE001 - 唤醒监听失败不应阻断原停止流程。
            logging.getLogger(__name__).warning("Gateway 停止唤醒失败 error_type=%s", type(exc).__name__)

    def bind_foreground_blockers(self, snapshot: Callable[[], list[dict[str, object]]]) -> None:
        with self._snapshot_lock:
            if self._foreground_snapshot is not None:
                raise RuntimeError("本代 Gateway 停机已绑定原前台派发器")
            self._foreground_snapshot = snapshot

    def bind_drain_escalation(self, cancel: Callable[[], None]) -> None:
        with self._snapshot_lock:
            if self._drain_escalation is not None:
                raise RuntimeError("本代 Gateway 停机已绑定派发器取消回调")
            self._drain_escalation = cancel
            escalated = self._drain_escalated
        if escalated:
            self._cancel_dispatch_drain(cancel)

    def escalate_drain(self) -> None:
        with self._snapshot_lock:
            if self._drain_escalated:
                return
            self._drain_escalated = True
            self.cancel_active = True
            cancel = self._drain_escalation
        if cancel is not None:
            self._cancel_dispatch_drain(cancel)

    @staticmethod
    def _cancel_dispatch_drain(cancel: Callable[[], None]) -> None:
        try:
            cancel()
        except Exception as exc:  # noqa: BLE001 - 仍需核实原责任并发布未排空事实。
            _print_gateway_loop_error("gateway_dispatch_drain_escalation_failed", "shutdown", exc)

    def foreground_blockers(self) -> list[dict[str, object]]:
        with self._snapshot_lock:
            snapshot = self._foreground_snapshot
        return snapshot() if snapshot is not None else []


# 在本进程内启动请求、后台和心跳服务。
def _cmd_gateway_run_threads(request: GatewayThreadsRequest, *, restart_marker=None):
    open_gateway_mcp_pool()
    _record_gil_state("startup")
    _record_runtime_manifest()
    _tune_gateway_gil_switch_interval()
    _configure_owner_capacity_maintenance(request.context, running=True)
    context = request.context
    paths = context.paths
    agent = context.agent
    stop_event = _GatewayHostStop()
    heartbeat_thread = threading.Thread(
        target=_gateway_heartbeat_loop,
        args=(context, stop_event),
        daemon=True,
    )
    # G4：启动恢复会把中断的回合重新入队并立即续跑，请求线程/后台线程在 HTTP 绑定前就能起模型命令。
    # 所以先按配置端口预登记，模型命令沙箱从一开始就带端口拒绝；绑定后 http_server.start() 再登记实际端口（同值幂等），
    # 绑定失败时注销预登记（在 _start_gateway_http 里）。http_port=0（不开 HTTP）时没有 Gateway 端口可拒，不预登记。
    from ..agent.attempt.sandbox import register_gateway_bound_port

    http_port = request.http_port
    if http_port > 0:
        register_gateway_bound_port(http_port)
    request_thread = threading.Thread(
        target=_gateway_request_loop,
        args=(context, paths, stop_event),
        daemon=True,
    )
    background_thread = threading.Thread(
        target=_gateway_background_main_loop,
        args=(context, stop_event),
        daemon=True,
    )
    pid = os.getpid()
    http_server = None
    # 就绪信号只能在这里之后发：heartbeat 一旦写了 "running"，父进程 start
    # 就认定网关就绪。若在 HTTP bind 之前启动 heartbeat 线程，绑定失败崩溃时
    # start 会对一个已死的网关谎报成功（旧时序：heartbeat 先写 running，再 bind）。
    try:
        with measure_restart_startup("listener_ready"):
            request_thread.start()
            background_thread.start()
            http_server = _start_gateway_http(agent, paths, http_port)
            binding = getattr(context, 'stop_lane_binding', None)
            if binding is not None:
                router = getattr(getattr(http_server, 'server', None), '_lanes', None)
                binding.set_result(router if router and router._stop_executor else None)
            request = replace(request, http_server=http_server)
            heartbeat_thread.start()
            state = {**_build_run_state(request, pid), **_restart_state_fields(restart_marker)}
            if not _commit_gateway_state(paths, state, context=context, pid=pid, replace=True):
                raise RuntimeError("gateway startup generation changed")
        startup = getattr(context, "startup_recovery", None)
        recovery_pending = startup is not None and startup.pending
        receipt = None
        if restart_marker is not None:
            receipt = announce_restart_completed(
                agent, restart_marker, requeued=request.requeued, paths=paths,
                expected_generation=context.process_identity,
                **({"recovery_pending": True} if recovery_pending else {}),
            )
            if receipt is not None:
                _commit_gateway_state(paths, receipt, context=context, pid=pid)
        if recovery_pending:
            def publish_recovery_completion():
                summary = {"processing_recovery_pending": False, "requeued_requests": startup.requeued,
                           "failed_processing_requests": startup.failed}
                if receipt is not None and "restart_receipt" in receipt:
                    summary["restart_receipt"] = {
                        **receipt["restart_receipt"], "requeued_requests": startup.requeued,
                        "processing_recovery_pending": False,
                    }
                _commit_gateway_state(paths, summary, context=context, pid=pid)

            startup.ready_callback.set_result(publish_recovery_completion)
    except BaseException:
        # HTTP单次启动失败时仍收回已出生的循环；完成通知只能在本代ready之后调用。
        _cmd_gateway_run_cleanup(GatewayRunCleanupRequest(context, pid, stop_event, heartbeat_thread,
            request_thread, background_thread, http_server, termination_status="failed", termination_reason="startup_failed"))
        raise
    limits = AdmissionLimits.from_config(agent.config)
    print(
        "[gateway-run] "
        f"status=running pid={pid} inflight_limits=user:{limits.user_inflight}"
        f"/global:{limits.global_inflight} http_port={http_port}",
        flush=True,
    )
    ready_event = getattr(context, "cold_start_ready_event", None)
    if ready_event is not None:
        ready_event.set()
    return stop_event, heartbeat_thread, request_thread, background_thread, http_server


# LLM: 仅在 _commit_gateway_state 的 updater 内抛出，令原子更新不落盘；不外泄给调用方。
# 类用途: 标记磁盘 state 已属其他代次。
class _StateOwnedElsewhere(Exception):
    pass


# LLM: 原state文件事务内比较本代身份；迟到终态只被拒绝，不触碰新代状态或发完成事件。
# 函数用途: 用原代次引用保护生命周期末写，兼容无context的旧调用。
def _commit_gateway_state(paths, payload: dict, *, context=None, pid=None, replace=False, drain_proof=None) -> bool:
    from ..agent.gateway_parts.gateway_state_bounds import (
        GATEWAY_STATE_WRITE_MAX_BYTES,
        GatewayStateOversized,
        fit_or_refuse,
    )

    def update(current):
        if pid is not None and current.get("pid") not in (None, pid):
            raise _StateOwnedElsewhere
        if context is not None:
            expected = dict(context.process_identity or {})
            if current.get("process_identity") and current["process_identity"] != expected:
                raise _StateOwnedElsewhere
            started = float(context.process_started_at or 0)
            if started and current.get("started_at") and float(current["started_at"]) != started:
                raise _StateOwnedElsewhere
        # GW-18/C1：合并结果先核紧凑状态预算；证明只由通过同代校验的原写者发布。
        fitted = fit_or_refuse({**({} if replace else current), **payload})
        if drain_proof is not None:
            try:
                write_json_file_atomic(paths.root / _GATEWAY_DRAIN_PROOF_NAME, drain_proof, durability="state")
            except (OSError, RuntimeError, ValueError) as exc:
                # 写者可能已经重命名文件。未确证同步时只公布失败事实，不让读者把残存文件当确认。
                payload["drain_proof"] = {"status": "write_unconfirmed", "error_type": type(exc).__name__}
                fitted["drain_proof"] = payload["drain_proof"]
        return fitted
    try:
        update_json_file_atomic(paths.state, update)
    except _StateOwnedElsewhere:
        return False
    except GatewayStateOversized:
        print(f"[gateway-run] state_write_refused reason=gateway_state_oversized max_bytes={GATEWAY_STATE_WRITE_MAX_BYTES}",
              file=sys.stderr, flush=True)
        return False
    return True


# LLM: G4：绑定失败时注销 _cmd_gateway_run_threads 预登记的端口（否则漏给同进程后续的模型命令沙箱）；
#   http_port=0（不开 HTTP）返回 None。调用方已在起线程前预登记了配置端口，这里只负责绑定与失败回滚。有副作用：绑定监听套接字。
#   受管 G1 凭据不可用时 server.start() 抛 GatewayLocalCredentialRequired，绑定不会发生。
# LLM: 内部C显式运输同一control/runtime，设施出生由原HTTP门核；默认不增加参数或另造鉴权。
# 函数用途: 按配置端口启动 Gateway HTTP 服务，绑定失败时回滚端口预登记。
def _start_gateway_http(agent, paths, http_port: int) -> GatewayHTTPServer | None:
    if http_port <= 0:
        return None
    config = agent.config
    http_params = GatewayHTTPServerParams(
        auth_middleware=_build_gateway_auth_middleware(config),
        bind_host=getattr(config, "gateway_bind_host", "127.0.0.1"),
        agent=agent,
    )
    try:
        return start_http_server(http_port, paths, params=http_params)
    except BaseException:
        from ..agent.attempt.sandbox import unregister_gateway_bound_port

        unregister_gateway_bound_port(http_port)
        raise


def _join_gateway_loops(request: GatewayRunCleanupRequest) -> list[str]:
    threads = {
        "heartbeat": request.heartbeat_thread,
        "request": request.request_thread,
        "background": request.background_thread,
    }
    host_stop = getattr(request, "stop_event", None)
    natural_deadline = getattr(host_stop, "natural_drain_deadline", None)
    if natural_deadline is None:
        deadline = time.monotonic() + _gateway_cleanup_wait(request, _NONBLOCKING_DRAIN_SECONDS)
    else:
        from ..agent.gateway_parts.request_worker import admission

        # 既等原请求的发布责任返回，也检查准入计数，避免把活跃续跑直接当成清理超时。
        while admission.snapshot()["total"] or request.request_thread.is_alive():
            remaining = natural_deadline - time.monotonic()
            if remaining <= 0:
                host_stop.escalate_drain()
                break
            interval = min(_RESTART_POLL_SECONDS, remaining)
            if request.request_thread.is_alive():
                request.request_thread.join(timeout=interval)
            else:
                time.sleep(interval)
        deadline = host_stop.cleanup_deadline
    for thread in threads.values():
        if thread.ident is not None:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return [name for name, thread in threads.items() if thread.is_alive()]


# LLM: 排空窗口之后才结清：先关闭本进程模型调用准入（停机准入栅栏），再把仍在途的调用由唯一账本按同一原因码记 failed
#   （用量按缺报）；关门后排空没收住的 worker 再登记新调用会被拒绝（MODEL_CALL_ADMISSION_CLOSED），不会留下新的在途调用。
#   调用明细由原模型账本保留；失败走容错进程诊断。覆盖本进程全部账本（构造即登记：Gateway agent、
#   进程内 runner worker、owner 池作用域 agent 等）；local/main 子进程 runner 各自收口。
# 函数用途: Gateway 停止时关闭模型调用准入，给还没结清的前台/后台模型调用留下"被中断、未结算"的事实，返回条数。
def _settle_interrupted_model_calls() -> int:
    try:
        from ..agent.agent_core.model.call_runtime import settle_open_model_calls_for_shutdown

        interrupted = settle_open_model_calls_for_shutdown()
    except Exception as exc:  # noqa: BLE001 - 停止收尾不能因账本模块出错而中断
        _print_gateway_loop_error("gateway_model_call_settlement_failed", "shutdown", exc)
        return 0
    return len(interrupted)


def _has_live_model_calls() -> bool:
    from ..agent.backends.bounded_call import bounded_call_drain_snapshot
    from ..agent.contracts.model_call_ledger import model_call_drain_snapshot

    return bool(bounded_call_drain_snapshot()) or any(
        retained for _, _, retained in model_call_drain_snapshot()
    )


# 停机时等 observe 后台执行器落账的上限（秒）：被取消的调用不再等网络（排队的不发送，在途的立即停等），正常几毫秒就写完；
# 这个等待只是防止丢掉最后一行结果和用量。
_NONBLOCKING_DRAIN_SECONDS = 2.0


# LLM: 决策线停机第一步：只取消本进程内登记的在途决策句柄，让等待中的可选增强立即回到原方案；随后最多等
#   _NONBLOCKING_DRAIN_SECONDS 让 observe 后台执行器把刚被取消的调用写完结果行与用量（被取消的调用不再等网络，通常几毫秒），
#   等不到也照常收尾。取消与等待各在自己的 try 里：取消在前、内容与原来相同，执行器模块导入或等待出错都不能跳过取消。
#   两步失败各走脱敏诊断，分别标记 gateway_decision_cancel_failed 与 gateway_decision_drain_failed，并继续收尾。
# 函数用途: Gateway 停止时取消本进程在途的决策请求，并有界等待后台 observe 调用落账。
def _gateway_cleanup_wait(request, maximum):
    background = getattr(getattr(request, "context", None), "background_shutdown", None)
    wait = background.restart_cleanup_wait(maximum) if hasattr(background, "restart_cleanup_wait") else maximum
    deadline = getattr(getattr(request, "stop_event", None), "cleanup_deadline", None)
    return wait if deadline is None else min(wait, max(0.0, deadline - time.monotonic()))


def _cancel_active_decisions(request: GatewayRunCleanupRequest) -> None:
    try:
        from ..agent.conversation.decision_policy import cancel_active_decisions_for_shutdown

        cancel_active_decisions_for_shutdown()
    except Exception as exc:  # noqa: BLE001 - 停止收尾不能因可选决策模块出错而中断
        _print_gateway_loop_error("gateway_decision_cancel_failed", "shutdown", exc)
    try:
        from ..agent.conversation.decision_observe_nonblocking import wait_nonblocking_idle

        wait = _gateway_cleanup_wait(request, _NONBLOCKING_DRAIN_SECONDS)
        natural_deadline = getattr(getattr(request, "stop_event", None), "natural_drain_deadline", None)
        if natural_deadline is not None:
            # 决策落账只消费自然排空窗口，保留升级取消后的发布时间。
            wait = min(wait, max(0.0, natural_deadline - time.monotonic()))
        wait_nonblocking_idle(wait)
    except Exception as exc:  # noqa: BLE001 - 等待落账只是尽力而为，出错不能影响取消或中断收尾
        _print_gateway_loop_error("gateway_decision_drain_failed", "shutdown", exc)


# LLM: 决策线停机收尾：排空之后把本进程还没落盘的决策点到达计数写出（平时每个 owner 最多每分钟合并一次，这里补上尾巴）。
#   写盘失败由计数模块自己记日志并把计数放回；这里只挡模块级异常，记异常类型事件 gateway_decision_reach_flush_failed，
#   不能中断收尾。只接在正常停止路径上，不注册 atexit：测试进程不受影响，异常退出仍会丢上次合并之后还没写盘的计数。
# 函数用途: Gateway 正常停止时把决策点诊断计数的尾巴写盘（写文件副作用）。
def _flush_decision_reach_counts() -> None:
    try:
        from ..agent.conversation.decision_reach_counts import flush_decision_reach_counts

        flush_decision_reach_counts()
    except Exception as exc:  # noqa: BLE001 - 停止收尾不能因诊断计数模块出错而中断
        _print_gateway_loop_error("gateway_decision_reach_flush_failed", "shutdown", exc)


# LLM: 停止收尾顺序固定：先置停止事件，再取消本进程在途决策（并最多等 2 秒让 observe 后台执行器落账），再停 HTTP 与
#   收三条循环，排空窗口后关闭模型调用准入并把仍在途的模型调用记成被停机中断（只记结构化事实，不猜用量），给本进程仍在跑的
#   子代理执行器打停机记号，再把决策点到达计数的尾巴落盘，
#   最后清 pid/停止请求并写心跳与收尾日志；
#   决策取消、账本结清或计数落盘出错只记异常类型事件，不能中断后续清理。改动须同步 test_gateway_decision_shutdown_cancel.py、
#   test_gateway_model_call_shutdown_settlement.py 与 Gateway 停止相关回归。
# 函数用途: Gateway 停止时收尾三条循环、结清在途模型调用、清理 pid/停止请求并写出是否完整排空的状态。
# 同时核对服务循环、后台片 finally 与物理模型退出，超预算仍保留未完成状态。
# 函数用途: 汇总本次真实服务收尾，后台未退或未结时不能仅凭循环结束签排空。
def _configure_owner_capacity_maintenance(context, *, running, timeout=_NONBLOCKING_DRAIN_SECONDS) -> bool:
    home_root = getattr(getattr(context.agent, "home_paths", None), "root", None)
    if home_root is None:
        return True
    from ..agent.user_space.owner_maintenance import configure_owner_capacity_maintenance

    if running:
        # RF-W8：无人监管的活跃占用沿用部署键 lease_stale_without_heartbeat_seconds 作陈旧阈值。
        stale_after = getattr(getattr(context.agent, "config", None), "lease_stale_without_heartbeat_seconds", None)
        context.agent._owner_capacity_maintenance_host = configure_owner_capacity_maintenance(
            home_root, running=True, stale_after_seconds=stale_after)
        return True
    host = getattr(context.agent, "_owner_capacity_maintenance_host", None)
    return configure_owner_capacity_maintenance(home_root, running=False, host=host,
                                                timeout=timeout)


def _join_owner_capacity_maintenance(request, alive_threads: list[str]) -> None:
    if not _configure_owner_capacity_maintenance(request.context, running=False,
                                                timeout=_gateway_cleanup_wait(request, _NONBLOCKING_DRAIN_SECONDS)):
        alive_threads.append("subagent-owner-capacity")


def _stop_http_for_handover(
    request: GatewayRunCleanupRequest, host_stop: _GatewayHostStop,
) -> dict[str, object] | None:
    started_at = time.monotonic()
    no_handover_deadline = float("inf")
    remaining = _gateway_cleanup_wait(request, no_handover_deadline)
    if remaining == no_handover_deadline:
        remaining = _NONBLOCKING_DRAIN_SECONDS
    else:
        # 给同一截止时间内的回执发布和已有轮询留出一个轮询间隔。
        remaining -= min(_RESTART_POLL_SECONDS, remaining / 2)
    return _start_gateway_http_stop(request, host_stop, started_at + remaining)()


def _start_gateway_http_stop(
    request: GatewayRunCleanupRequest, host_stop: _GatewayHostStop, deadline: float,
) -> Callable[[], dict[str, object] | None]:
    """异步关闭 HTTP 和插件。超时后仍由原 Gateway 持有收尾责任。"""
    finished_at = None
    error_type = None

    def stop_http():
        nonlocal finished_at, error_type
        try:
            internal_wait = min(_NONBLOCKING_DRAIN_SECONDS, max(0.0, deadline - time.monotonic()))
            request.http_server.stop(timeout=internal_wait)
        except BaseException as exc:  # noqa: BLE001 - 后台异常必须交还原宿主，不能显示成停止成功。
            error_type = type(exc).__name__
        finally:
            finished_at = time.monotonic()

    # 插件关闭可能在进程退出与资源账写入之间等待，旧进程必须等原关闭链跑完。
    worker = threading.Thread(target=copy_context().run, args=(stop_http,),
                              name="gateway-http-stop", daemon=False)
    worker.start()
    host_stop.pending_http_stop = worker

    def finish():
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if worker.is_alive() or finished_at is None or finished_at > deadline:
            reason = "http_shutdown_deadline_exceeded"
        elif error_type is not None:
            reason = "http_shutdown_failed"
        else:
            host_stop.pending_http_stop = None
            return None
        ref = {
            "reason": reason,
            "ref": "gateway_http_server.stop",
            "side_effect_state": "unknown",
            "next_step": "用 my-agent gateway status 核验原实例，确认原进程和插件资源结清后再启动 Gateway。",
        }
        if error_type is not None:
            ref["error_type"] = error_type
        print(f"[gateway-run] {reason} pid={request.pid} ref={ref['ref']} "
              f"side_effect_state=unknown {ref['next_step']}", file=sys.stderr, flush=True)
        return ref

    return finish


def _cmd_gateway_run_cleanup(request: GatewayRunCleanupRequest) -> dict[str, object]:
    """Interrupt active turns, then drain loops and owned slices within the stop budget; durable work is resumed at startup."""
    background = getattr(request.context, "background_shutdown", None)
    stop_event = request.stop_event
    host_stop = stop_event if isinstance(stop_event, _GatewayHostStop) else None
    natural_drain = host_stop is not None and request.termination_status == "stopped" and not host_stop.planned_handover
    checkpoint = host_stop is not None and host_stop.update_deadline is not None
    candidates = None
    if host_stop is not None:
        if checkpoint:
            from ..agent.agent_core.model.call_runtime import begin_model_call_shutdown

            host_stop.cleanup_deadline = host_stop.update_deadline
            candidates = background.checkpoint_for_update(deadline=host_stop.cleanup_deadline)
            begin_model_call_shutdown()
        elif natural_drain:
            from ..agent.agent_core.model.call_runtime import begin_model_call_shutdown

            config = getattr(request.context.agent, "config", None)
            timeout = getattr(config, "gateway_stop_timeout", AgentConfig.gateway_stop_timeout)
            reserve = min(_NONBLOCKING_DRAIN_SECONDS, timeout / 5)
            # 给停止请求投递、最终回执及进程退出各留轮询余量。
            host_stop.cleanup_deadline = time.monotonic() + timeout - 2 * min(_RESTART_POLL_SECONDS, reserve)
            host_stop.natural_drain_deadline = host_stop.cleanup_deadline - reserve
            begin_model_call_shutdown()
        # 普通停止同样立即中断在跑回合，不再空等它们自然结束；收尾仍受上面的 gateway_stop_timeout 期限约束，
        # 被宿主停机中断的回合留在 processing，由下一代 Gateway 启动恢复按原安全核对重排续跑。
        host_stop.begin(cancel_active=True)
    else:
        stop_event.set()
    if background is not None:
        background.stop()
    if checkpoint:
        host_stop.escalate_drain()
    finish_mcp = begin_gateway_mcp_drain()
    finish_http = None
    if request.http_server and checkpoint:
        finish_http = _start_gateway_http_stop(request, host_stop, host_stop.cleanup_deadline)
    _cancel_active_decisions(request)
    if request.http_server and not checkpoint:
        if host_stop is not None and host_stop.planned_handover:
            http_ref = _stop_http_for_handover(request, host_stop)
            if http_ref is not None:
                # cleanup_error 同时约束旧的显式强制策略；关闭链未核清时不得发布接班许可。
                return {
                    "status": "cleanup", "pid": request.pid, "drain_complete": False,
                    "cleanup_error": http_ref["reason"], "unresolved_operation_refs": [http_ref],
                }
        elif natural_drain:
            finish_http = _start_gateway_http_stop(request, host_stop, host_stop.cleanup_deadline)
        else:
            request.http_server.stop()
    report = _finish_gateway_run_cleanup(request, host_stop, natural_drain=natural_drain, finish_http=finish_http,
                                         finish_mcp=finish_mcp)
    if checkpoint:
        background.finalize_update_commits()
        report["update_resume_refs"] = candidates
    return report


def _finish_deferred_http_stop(request: GatewayRunCleanupRequest, host_stop: _GatewayHostStop) -> None:
    worker = host_stop.pending_http_stop
    if worker is not None:
        # 未完成标记已由主线程发表，保留原 PID 和生命周期锁直到该关闭链返回。
        worker.join()
        host_stop.pending_http_stop = None
        try:
            _finish_gateway_run_cleanup(replace(request, termination_status="failed"), host_stop,
                                        natural_drain=host_stop.natural_drain_deadline is not None)
        except Exception as exc:  # noqa: BLE001 - 原排空失败回执已发表，单独记录后续清理异常。
            _print_gateway_loop_error("gateway_deferred_cleanup_failed", "shutdown", exc)


def _finish_gateway_run_cleanup(
    request: GatewayRunCleanupRequest, host_stop: _GatewayHostStop | None, *, natural_drain: bool,
    finish_http: Callable[[], dict[str, object] | None] | None = None,
    finish_mcp: Callable[[float], int] | None = None,
) -> dict[str, object]:
    background = getattr(request.context, "background_shutdown", None)
    alive_threads = _join_gateway_loops(request)
    http_ref = finish_http() if finish_http is not None else None
    _join_owner_capacity_maintenance(request, alive_threads)
    checkpoint = host_stop is not None and host_stop.update_deadline is not None
    background_blockers = []
    if background is not None:
        if natural_drain or checkpoint:
            background_blockers = background.wait(deadline=host_stop.cleanup_deadline)
        else:
            background_blockers = background.wait()
    from ..agent.concurrency.restart_gate import executing_tool_snapshot
    from ..agent.conversation.background_shutdown import model_shutdown_blockers
    from ..agent.gateway_parts.request_worker import admission

    foreground_refs = host_stop.foreground_blockers() if natural_drain or checkpoint else []
    unresolved_refs = [*executing_tool_snapshot(limit=None), *foreground_refs]
    foreground_total = admission.snapshot()["total"]
    unidentified = foreground_total - len(foreground_refs)
    if unidentified > 0:
        unidentified_ref = {"reason": "foreground_turn_unsettled", "ref": "gateway_admission",
                            "count": unidentified}
        if natural_drain or checkpoint:
            unidentified_ref["side_effect_state"] = "unknown"
        unresolved_refs.append(unidentified_ref)
    if http_ref is not None:
        unresolved_refs.append(http_ref)
    if finish_mcp is not None:
        remaining = finish_mcp(_gateway_cleanup_wait(request, _NONBLOCKING_DRAIN_SECONDS))
        if remaining:
            unresolved_refs.append({"reason": "mcp_shutdown_unconfirmed", "ref": "mcp_pool", "count": remaining,
                                    "side_effect_state": "unknown",
                                    "next_step": "等待原服务退出并复核工具回执，再决定是否重启。"})
    drain_complete = not alive_threads and not background_blockers and not unresolved_refs
    interrupted_model_calls = 0
    # 普通停止只能在物理执行返回后结清遗留逻辑账；仍被调用持有的模型句柄留作未排空证明。
    if natural_drain and drain_complete:
        # 进程内 runner 可比请求和后台循环活得更久。只使用原宿主余量，不续期也不代还句柄。
        while _has_live_model_calls():
            remaining = host_stop.cleanup_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_RESTART_POLL_SECONDS, remaining))
        else:
            interrupted_model_calls = _settle_interrupted_model_calls()
    elif not natural_drain:
        interrupted_model_calls = _settle_interrupted_model_calls()
    background_blockers.extend(model_shutdown_blockers())
    drain_complete = drain_complete and not background_blockers
    resume_refs = []
    if natural_drain and background_blockers and not alive_threads and not unresolved_refs and background is not None:
        resume_refs = background.natural_stop_resume_refs(background_blockers, request.context.process_identity)
    if checkpoint:
        # Neither optional diagnostics nor an all-owner inventory may delay publication.
        # Scope tokens and registered sessions survive in their original owner stores.
        host_shutdown_executors = _mark_host_shutdown_executors(deadline=host_stop.cleanup_deadline)
        surviving_background_sessions = None
    else:
        host_shutdown_executors = _mark_host_shutdown_executors()
        surviving_background_sessions = _record_surviving_background_sessions(request)
        _flush_decision_reach_counts()
    if host_stop is None or (host_stop.pending_http_stop is None
                             and (not checkpoint or time.monotonic() < host_stop.cleanup_deadline)):
        paths = request.context.paths
        try:
            remove_pid_file_if_owned(paths.pid)
        except OSError:
            pass
        remove_gateway_stop_request_if_owned(
            paths.stop_request,
            _gateway_context_process_identity(request.context),
            process_started_at=request.context.process_started_at,
        )
        state_path = getattr(paths, "state", None)
        current = read_json_file(state_path) if state_path is not None and not checkpoint else {}
        if not checkpoint and (current.get("pid") in (None, request.pid) and
                (not current.get("process_identity") or current.get("process_identity") == request.context.process_identity)):
            _write_gateway_heartbeat(paths, request.context.agent, status=request.termination_status,
                                     pid=request.pid, context=request.context)
    cleanup_payload = {
        "status": "cleanup",
        "pid": request.pid,
        "termination_status": request.termination_status,
        "termination_reason": request.termination_reason,
        "shutdown_mode": "checkpoint" if checkpoint else "host_drain" if natural_drain else "cancel_active",
        **({"cleanup_error": http_ref["reason"]} if checkpoint and http_ref is not None else {}),
        **({"background_session_scan_deferred": True} if checkpoint else {}),
        "drain_complete": drain_complete,
        "alive_threads": alive_threads,
        "background_blockers": background_blockers,
        **({"background_resume_refs": resume_refs} if resume_refs else {}),
        "unresolved_operation_refs": unresolved_refs,
        "interrupted_model_calls": interrupted_model_calls,
        "host_shutdown_executors": host_shutdown_executors,
        "surviving_background_sessions": surviving_background_sessions,
        "updated_at": time.time(),
    }
    print(
        "[gateway-run] "
        f"status={request.termination_status} pid={request.pid} "
        f"reason={request.termination_reason or 'unspecified'} drain_complete={str(drain_complete).lower()} "
        f"interrupted_model_calls={interrupted_model_calls} surviving_background_sessions={surviving_background_sessions}",
        flush=True,
    )
    return cleanup_payload


# LLM: 关门结清之后调用：给本进程仍在执行区间里的子代理执行器，在各自 attempt 上记“被宿主停机中断”
#   （runtime_db.executor_liveness.mark_in_process_executors_host_shutdown）。进程退出把它们带走时，重启收尾按
#   host_shutdown_interrupted 收口，不再笼统记成 runner_error。出错只记异常类型事件 gateway_executor_shutdown_mark_failed，
#   不能中断收尾。改事件名或字段同步 test_gateway_model_call_shutdown_settlement.py。
# 函数用途: Gateway 停止时给本进程在跑的子代理执行器打上停机记号，返回打上的个数（写各自运行库）。
def _mark_host_shutdown_executors(*, deadline=None) -> int:
    try:
        from ..agent.runtime_db.executor_liveness import mark_in_process_executors_host_shutdown

        if deadline is not None:
            return mark_in_process_executors_host_shutdown(deadline=deadline)
        return mark_in_process_executors_host_shutdown()
    except Exception as exc:  # noqa: BLE001 - 停止收尾不能因停机记号出错而中断
        _print_gateway_loop_error("gateway_executor_shutdown_mark_failed", "shutdown", exc)
        return 0


# LLM: 停机时受管后台进程按设计继续存活；这里只在排空后列一次仍未终态的会话并写事件 gateway_background_sessions_surviving
#   （count + 每条投影，含监听范围事实），扫描出错只记 gateway_background_sessions_scan_failed 的异常类型；不停止任何进程。
#   改事件名或字段要同步 test_gateway_background_sessions_shutdown.py。
# 函数用途: Gateway 停止时告诉用户还有哪些后台进程会继续跑，返回条数。
def _record_surviving_background_sessions(request: GatewayRunCleanupRequest) -> int:
    agent = request.context.agent
    try:
        from ..agent.gateway_parts.background_sessions import surviving_background_sessions

        rows = surviving_background_sessions(agent)
    except Exception as exc:  # noqa: BLE001 - 停止收尾不能因后台会话目录出错而中断
        _print_gateway_loop_error("gateway_background_sessions_scan_failed", "shutdown", exc)
        return 0
    return len(rows)


# LLM: 停机 state 已由 termination 记录写好；这里只把停机后仍存活的后台会话数并进 state.json 供 my-agent status 投影，
#   保留原 status/termination 字段；会话详情由原后台会话命令读取。
# 函数用途: 把"停机后还有 N 条后台进程在跑"写进 Gateway 状态文件。
def _record_surviving_background_sessions_state(paths: GatewayPaths, cleanup: dict[str, object], *, context=None) -> None:
    payload = {
        "surviving_background_sessions": int(cleanup.get("surviving_background_sessions") or 0),
        "updated_at": time.time(),
    }
    _commit_gateway_state(paths, payload, context=context, pid=cleanup.get("pid"))


# LLM: The context identity is captured before startup mutations. Tests/legacy embedders that did
# not populate it fall back to this process, but production never derives identity from a PID file
# that a successor may already have replaced.
# 函数用途: 取得当前 Gateway 生命周期自身的进程指纹，供停止等待、分类和清理复用。
def _gateway_context_process_identity(context: GatewayRunContext) -> dict[str, object]:
    identity = dict(context.process_identity or {})
    return identity or build_process_identity()


# LLM: Service wait accepts only a stop marker matching this exact process generation. Stale or
# malformed files remain observable on disk but cannot terminate a freshly started Gateway.
# A safe-restart request targeting this pid is drained here (stop requests win over restarts).
# 函数用途: 等待真正发给当前 Gateway 的停止请求，或执行指向本进程的安全重启排空；忽略上一代遗留文件。
def _run_gateway_service_loop(context: GatewayRunContext, *, memory_tracing=None) -> object:
    """Keep the Gateway alive without running a global model-driven planner.

    Active user turns run in the request pool and durable continuations run in
    the owner-scoped background loop.  A process-wide dispatch watch has no
    owner authority and can repeatedly spend model calls on stale local/main
    records, so the service thread only waits for the explicit stop record.
    """
    process_identity = _gateway_context_process_identity(context)
    memory_refresh_error = None
    # 启动阶段的常驻对象移入永久代，第 2 代回收不再反复扫描它们；引用计数照常释放对象。
    gc.freeze()
    try:
        while True:
            if memory_tracing is not None:
                from ..agent.settings.live_switches import refresh_live_switches

                try:
                    refresh_live_switches(context.config)
                    memory_tracing.refresh(context.config)
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    # 配置短暂不可读不能终止服务；只报异常类型，不回显配置正文或秘密。
                    error_type = type(exc).__name__
                    if memory_refresh_error != error_type:
                        _print_gateway_loop_error("gateway.memory.config_refresh", "gateway", RuntimeError(error_type))
                    memory_refresh_error = error_type
                else:
                    memory_refresh_error = None
            if context.paths.stop_request.exists():
                payload = read_json_file(context.paths.stop_request)
                if stop_request_targets_process(
                    payload,
                    process_identity,
                    process_started_at=context.process_started_at,
                ):
                    return {"summary": "stop requested", "stop_request": payload}
            restart_report = drain_for_requested_restart(context, process_identity)
            if restart_report is not None:
                return restart_report
            time.sleep(_RESTART_POLL_SECONDS)
    finally:
        gc.unfreeze()


# LLM: 仅进程内保存原handler及同代公告目标，兼容原字典调用方；不增加持久生命周期权威。
# 类用途: 让恢复函数能先撤销诊断公告，再注销本次安装的SIGUSR1。
# LLM: 信号回调只置位；全线程帧读取和stderr IO放在守护线程，避免C信号处理器遍历活动帧。
# 类用途: 管理本代SIGUSR1栈导出线程及其停止事件，不改变独立C停滞看门狗。
class _GatewayStackDumper:
    def __init__(self, dump_root: Path | None = None) -> None:
        self.pending = threading.Event()
        self.stopping = threading.Event()
        self.memory_report = None
        # 有网关根时栈写进专用 gateway_hang_dump.log（有大小上限）；gateway.log 只留一行指引，不再被大段栈撑到轮转。
        self.dump_root = dump_root
        self.thread = threading.Thread(target=self._run, name="gateway-sigusr1-dumper", daemon=True)

    def _run(self) -> None:
        while True:
            self.pending.wait()
            self.pending.clear()
            if self.stopping.is_set():
                return
            try:
                if self.dump_root is not None:
                    self._dump_to_file()
                else:
                    self._dump_to_stderr()
            except Exception as exc:  # 诊断失败不能杀掉下一次信号的导出能力。
                _print_gateway_loop_error("gateway.diagnostics.sigusr1", "gateway", exc)
            memory_report = self.memory_report
            if memory_report is not None:
                try:
                    # 复用原私有日志及旋转，不另存堆对象、快照或无限诊断文件。
                    report = memory_report()
                    if report is not None:
                        sys.stderr.write("Gateway SIGUSR1 memory " + json.dumps(report, ensure_ascii=False) + "\n")
                        sys.stderr.flush()
                except Exception as exc:
                    _print_gateway_loop_error("gateway.diagnostics.memory", "gateway", exc)
                finally:
                    # 守护线程下一次等待不能继续钉住已清理的Agent或上一份报告。
                    memory_report = report = None

    # 函数用途: 栈写进专用转储文件，gateway.log 只留一行指引。
    def _dump_to_file(self) -> None:
        count = hang_diagnostics.write_python_thread_dump(self.dump_root, title="Gateway SIGUSR1 Python thread dump")
        sys.stderr.write(f"Gateway SIGUSR1 thread dump: {count} threads -> "
                         f"{Path(self.dump_root) / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME}\n")
        sys.stderr.flush()

    # 函数用途: 无网关根（旧调用方）时沿原 stderr 全量输出。
    def _dump_to_stderr(self) -> None:
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        frames = sys._current_frames()
        try:
            parts = ["Gateway SIGUSR1 Python thread dump\n"]
            for ident, frame in frames.items():
                parts.append(f"Thread {names.get(ident, 'unknown')} (ident={ident}):\n")
                parts.extend(traceback.format_stack(frame))
            sys.stderr.write("".join(parts))
            sys.stderr.flush()
        finally:
            # 帧引用不得跨事件保留，否则会把业务线程局部变量一直钉在内存中。
            frames.clear()

    def close(self) -> None:
        self.memory_report = None
        self.stopping.set()
        self.pending.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=2.0)


class _GatewaySignalHandlers(dict[int, object]):
    # LLM: 参数来自本次真实Gateway上下文；不由磁盘补造身份，不安装信号。
    # 函数用途: 记录当前网关诊断注册的恢复资料。
    def __init__(self, paths: GatewayPaths, identity: dict[str, object]) -> None:
        super().__init__()
        self.paths, self.identity = paths, dict(identity)
        self.diagnostic_published = False
        self.stack_dumper: _GatewayStackDumper | None = None
        self.diagnostic_handler = None


# LLM: 公告只是同代SIGUSR1注册事实，不授健康或停止权；无state路径不发表，不能阻断独立的TERM/INT处理。
# 函数用途: 在已绑定本代的原状态中发布或撤销栈信号标记，轻量停止上下文没有诊断状态时不写文件。
def _publish_gateway_diagnostic_signal(previous: _GatewaySignalHandlers, enabled: bool) -> bool:
    state_path = getattr(previous.paths, "state", None)
    if state_path is None:
        return False
    report = read_json_file_report(state_path, context="gateway.diagnostics.publish.read")
    state = report.payload or {}
    if report.load_error is not None:
        return False
    if state.get("process_identity") != previous.identity or state.get("pid") != previous.identity.get("pid"):
        return not enabled
    from ..agent.gateway_parts.gateway_state_bounds import fit_or_refuse

    try:
        # GW-18/C1：在已读回的本代 state 上加一个布尔标记，最终结果同样按写预算核对（超限抛 ValueError 子类）。
        write_json_file_atomic(state_path, fit_or_refuse({**state, "diagnostic_sigusr1": enabled}))
    except (OSError, RuntimeError, ValueError):
        return False
    return True


# LLM: TERM/INT只写绑定启动原身份的停止请求；USR1只置事件并公告，持久诊断只装文件/GC不抢信号。
# 函数用途: 安装停止处理及全线程栈导出，返回原handler供原生命周期恢复。
def _install_gateway_signal_handlers(
    paths: GatewayPaths, process_identity: dict[str, object], *, memory_report=None,
) -> dict[int, object]:
    previous = _GatewaySignalHandlers(paths, process_identity)
    try:
        hang_diagnostics.install(paths.root, register_signal=False)
    except Exception as exc:
        _print_gateway_loop_error("gateway.diagnostics.install", "gateway", exc)
    try:
        faulthandler.enable(all_threads=True)
    except (OSError, RuntimeError, ValueError):
        pass

    # LLM: 仅把原启动身份交回规范停止请求入口，不直接终止业务线程。
    # 函数用途: 保留TERM/INT的原停止语义。
    def handler(signum: int, _frame: object) -> None:
        _record_gateway_signal_stop_request(paths, signum, process_identity)

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, handler)
    if hasattr(signal, "SIGUSR1"):
        old_usr1 = signal.getsignal(signal.SIGUSR1)
        dumper = _GatewayStackDumper()
        dumper.dump_root = getattr(paths, "root", None)
        dumper.memory_report = memory_report
        pending = dumper.pending

        # 函数用途: 信号上下文只发安全标记，栈采集、格式化和IO全部留给守护线程。
        def mark_stack_dump(_signum: int, _frame: object) -> None:
            pending.set()

        try:
            dumper.thread.start()
            signal.signal(signal.SIGUSR1, mark_stack_dump)
        except (OSError, RuntimeError, ValueError):
            dumper.close()
        else:
            previous[signal.SIGUSR1] = old_usr1
            previous.stack_dumper = dumper
            previous.diagnostic_handler = mark_stack_dump
            previous.diagnostic_published = _publish_gateway_diagnostic_signal(previous, True)
    return previous


# LLM: cleanup结束才撤同代公告和原信号；撤公告失败仍保USR1到stderr，独立文件/GC资源的关闭不影响该handler。
# 函数用途: 网关清理后恢复原信号处理方式，并注销本次栈导出。
def _restore_gateway_signal_handlers(previous: dict[int, object]) -> None:
    keep_usr1 = (isinstance(previous, _GatewaySignalHandlers) and previous.diagnostic_published
                 and not _publish_gateway_diagnostic_signal(previous, False))
    usr1 = getattr(signal, "SIGUSR1", None)
    for signum, handler in previous.items():
        if signum != usr1 or not keep_usr1:
            signal.signal(signum, handler)
    if isinstance(previous, _GatewaySignalHandlers):
        if previous.stack_dumper is not None:
            # 公告撤销失败时只保留原栈出口，不能因此保留旧Agent的内存采集闭包。
            previous.stack_dumper.memory_report = None
        if previous.stack_dumper is not None and not keep_usr1:
            previous.stack_dumper.close()
        try:
            hang_diagnostics.close()
        except Exception as exc:
            _print_gateway_loop_error("gateway.diagnostics.close", "gateway", exc)


# LLM: 快照保留 signal、父进程和 systemd 环境事实；只有属于本代进程的已有停止请求
# 才追加 observed，上一代遗留文件必须被本次 signal 的精确目标记录替换。
#   process_identity 必须是主循环比对用的同一份启动身份；现算的身份可能因主机名变化与之不符，停止请求会被一直忽略。
# 函数用途: 原子写入绑定当前进程代次、可供等待和事后审计共同读取的信号停止请求。
def _record_gateway_signal_stop_request(
    paths: GatewayPaths, signum: int, process_identity: dict[str, object],
) -> dict[str, object]:
    observed_at = time.time()
    existing = read_json_file(paths.stop_request) if paths.stop_request.exists() else {}
    process_identity = dict(process_identity)
    signal_name = signal.Signals(signum).name if signum in signal.Signals.__members__.values() else str(signum)
    snapshot: dict[str, object] = {
        "number": int(signum),
        "name": signal_name,
        "observed_at": observed_at,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "parent_cmdline": _linux_process_cmdline(os.getppid()),
        "systemd": {
            key.lower(): str(os.environ.get(key) or "")
            for key in ("INVOCATION_ID", "JOURNAL_STREAM", "NOTIFY_SOCKET")
            if os.environ.get(key)
        },
        "preexisting_stop_request": bool(existing),
    }
    if existing and stop_request_targets_process(existing, process_identity):
        payload = {
            **existing,
            "target_process": process_identity,
            "signal_observed": snapshot,
        }
    else:
        payload = {
            "requested_at": observed_at,
            "reason": f"received {signal_name}",
            "source": "signal",
            "planned": False,
            "target_process": process_identity,
            "signal": snapshot,
        }
    write_json_file_atomic(paths.stop_request, payload)
    return payload


def _linux_process_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()[:4096]
    except OSError:
        return ""
    return " ".join(part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part)


# LLM: 离线更新排空停止不启动旧版本继任者，普通 restart 保持原流程。
# 函数用途: 离线更新排空停止不启动旧版本继任者，普通 restart 保持原流程。 修改需同步原控制、恢复或权限测试。
def _classify_gateway_service_return(
    context: GatewayRunContext,
    report: object,
) -> _GatewayServiceTermination:
    """A service loop may return cleanly only after an explicit stop record."""
    if isinstance(report, dict):
        summary = str(report.get("summary") or "")
    else:
        summary = str(getattr(report, "summary", "") or "")
    if isinstance(report, dict) and isinstance(report.get("restart"), dict):
        marker = report["restart"]
        return _GatewayServiceTermination(
            "stopped",
            "planned_update_stop" if marker.get("operation") == "stop_for_update" else "planned_restart",
            str(marker.get("reason") or "safe restart"),
            summary,
            0,
            {"restart_request_id": str(marker.get("request_id") or "")},
        )
    stop_payload: dict[str, object] | None = None
    if isinstance(report, dict) and isinstance(report.get("stop_request"), dict):
        stop_payload = dict(report["stop_request"])
    elif context.paths.stop_request.exists():
        stop_payload = read_json_file(context.paths.stop_request)
    if stop_payload is not None and stop_request_targets_process(
        stop_payload,
        _gateway_context_process_identity(context),
        process_started_at=context.process_started_at,
    ):
        reason = str(stop_payload.get("reason") or "stop requested")
        if str(stop_payload.get("source") or "") == "signal":
            return _GatewayServiceTermination(
                "stopped",
                "signal_shutdown",
                reason,
                summary,
                0,
                {"signal": dict(stop_payload.get("signal") or {})},
            )
        details = {"signal_observed": dict(stop_payload.get("signal_observed") or {})} if stop_payload.get("signal_observed") else None
        return _GatewayServiceTermination("stopped", "planned_stop", reason, summary, 0, details)
    return _GatewayServiceTermination(
        "failed",
        "unexpected_service_loop_return",
        "gateway service loop returned without a stop request",
        summary,
        2,
    )


# 将停止或异常返回绑定到原进程身份，保留同代诊断事实。
def _record_gateway_service_termination(
    paths: GatewayPaths,
    agent: object,
    pid: int,
    termination: _GatewayServiceTermination,
    *,
    context: GatewayRunContext | None = None,
) -> None:
    payload = {
        "status": termination.status,
        "pid": pid,
        "stopped_at": time.time(),
        "termination_kind": termination.kind,
        "termination_reason": termination.reason,
        "summary": termination.summary,
        "exit_code": termination.exit_code,
    }
    if termination.details:
        payload.update(termination.details)
    failed = termination.status == "failed"
    if failed:
        payload["error_code"] = "GATEWAY_SERVICE_LOOP_UNEXPECTED_RETURN"
    _publish_gateway_terminal_state(paths, payload, pid, context)


def _publish_gateway_terminal_state(paths, payload: dict, pid: int, context: GatewayRunContext | None) -> None:
    if context is not None:
        payload.update(_gateway_termination_identity_fields(paths, context))
    _commit_gateway_state(paths, payload, context=context, pid=pid, replace=True)


# LLM: 身份只取捕获的context，不从旧文件补造；诊断公告仅在原state同PID/完整身份时继承，直到实际注销。
# 函数用途: 为终态保留本代身份及仍有效的栈信号注册事实。
def _gateway_termination_identity_fields(paths: GatewayPaths, context: GatewayRunContext) -> dict:
    identity = dict(context.process_identity)
    fields = {"process_identity": identity, "started_at": context.process_started_at}
    report = read_json_file_report(paths.state, context="gateway.diagnostics.termination.read")
    state = report.payload or {}
    if (report.load_error is None and state.get("process_identity") == identity
            and state.get("pid") == identity.get("pid")):
        if state.get("diagnostic_sigusr1") is True:
            fields["diagnostic_sigusr1"] = True
        # failed/stopped仍要绑定原重启请求，避免严格readiness把明确失败误投影成starting。
        fields.update({key: state[key] for key in ("restart_request_id", "restart_receipt", "cleanup_result",
            "forced_after_drain_timeout", "unresolved_operation_refs") if key in state})
    return fields


_GATEWAY_DRAIN_PROOF_NAME = "gateway_drain_incomplete.json"


# LLM: 只原子更新既有state的排空失败事实，不以文件截断制造Supervisor假身份错误。
# 函数用途: 保留未退出线程诊断并发布排空未完成终态。
def _record_gateway_drain_failure(
    paths: GatewayPaths,
    agent: object,
    pid: int,
    cleanup: dict[str, object],
    *,
    context=None,
) -> None:
    payload = {
        "status": "failed",
        "pid": pid,
        "error_code": "GATEWAY_DRAIN_INCOMPLETE",
        "termination_kind": "drain_incomplete",
        "termination_reason": "gateway execution was still unsettled at the drain deadline",
        "side_effect_state": "unknown",
        "next_step": "启动同一 Gateway 配置后按原请求与尝试身份核对恢复回执，避免重放未确认的副作用",
        "alive_threads": list(cleanup.get("alive_threads") or []),
        "cleanup_result": dict(cleanup),
        "updated_at": time.time(),
        "exit_code": 2,
    }
    drain_proof = None
    if context is not None and cleanup.get("shutdown_mode") == "host_drain":
        from ..agent.common.json_io import serialize_private_json_no_newline
        from ..agent.gateway_parts.gateway_state_bounds import refs_digest

        unresolved = list(cleanup.get("unresolved_operation_refs") or [])
        background = list(cleanup.get("background_blockers") or [])
        digest = refs_digest([*unresolved, *background])
        drain_proof = {
            "schema_version": "gateway_drain_incomplete.v1",
            "pid": pid,
            "process_identity": dict(context.process_identity),
            "process_started_at": context.process_started_at,
            "side_effect_state": "unknown",
            "unresolved_operation_refs": unresolved,
            "background_blockers": background,
            "alive_threads": payload["alive_threads"],
            "refs_digest": digest,
            "observed_at": payload["updated_at"],
        }
        serialized = serialize_private_json_no_newline(drain_proof, sort_keys=True).encode("utf-8")
        # 挂在 state 上的是本代最后一次观察，不影响原 processing 领取和恢复记录的所有权。
        payload["drain_proof"] = {
            "status": "durable", "ref": _GATEWAY_DRAIN_PROOF_NAME, "refs_digest": digest,
            "sha256": hashlib.sha256(serialized).hexdigest(),
        }
    _commit_gateway_state(paths, payload, context=context, pid=pid, drain_proof=drain_proof)


# LLM: 发布沿原状态路径原子替换，事件语义不变，不签排空完成。
# 函数用途: 记录网关被键盘中断的终态。
def _record_gateway_run_interrupted(paths, agent, pid: int, *, context: GatewayRunContext | None = None) -> None:
    payload = {"status": "interrupted", "pid": pid, "stopped_at": time.time()}
    _publish_gateway_terminal_state(paths, payload, pid, context)


# LLM: 错误沿原事件口记录，state原子发布避免读者观察半截JSON。
# 函数用途: 保存本次网关异常退出事实。
def _record_gateway_run_failed(paths, agent, pid: int, exc: Exception, *, context: GatewayRunContext | None = None) -> None:
    payload = {"status": "failed", "pid": pid, "error": str(exc), "updated_at": time.time()}
    _publish_gateway_terminal_state(paths, payload, pid, context)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


# 将已验证配置的路径交给服务安装器。
def cmd_gateway_install(args) -> int:
    from .common import frozen_gateway_arguments

    args = frozen_gateway_arguments(args)
    success = install_service(force=args.force, config_path=Path(args.config))
    return 0 if success else 1


def cmd_gateway_uninstall(args) -> int:
    success = uninstall_service()
    return 0 if success else 1


def _refuse_retired_gateway_replacement(paths) -> bool:
    """换代前只读原状态，保留旧服务的运行权和未结工作。"""
    from ..agent.gateway_parts.standalone_sources import (
        StandaloneSourceUnproven,
        check_standalone_sources,
    )

    try:
        check_standalone_sources(paths)
    except StandaloneSourceUnproven as exc:
        print(json.dumps({"ok": False, "error_code": exc.error_code, "error": str(exc),
                          "effect_outcome": "not_started"}, ensure_ascii=False), file=sys.stderr)
        return True
    return False


# 函数用途: 启动后台 Gateway；--force 时先停掉正在运行的实例再启动新进程，并等待就绪。
def cmd_gateway_start(args) -> int:
    from .common import frozen_gateway_arguments

    args = frozen_gateway_arguments(args)
    agent = make_lightweight_cli_agent_context(args, factory=make_agent)
    paths = gateway_paths(agent)
    if args.force and _refuse_retired_gateway_replacement(paths):
        return 2
    paths.root.mkdir(parents=True, exist_ok=True)
    pid = get_running_pid(paths.pid)
    if pid and is_pid_alive(pid) and not args.force:
        record = read_pid_record(paths.pid)
        print(f"gateway 已在运行 pid={pid}")
        print(f"status: {paths.state}")
        if record:
            print(f"start_time: {record.get('start_time')}")
        return 0
    if pid and is_pid_alive(pid) and args.force:
        if refuse_stopping_hosting_gateway(pid):
            return 2
        _write_gateway_stop_request(
            paths,
            reason="force restart before start",
            target_pid=pid,
        )
        if not wait_for_pid_exit(pid, agent.config.gateway_stop_timeout):
            terminate_pid(pid)
            wait_for_pid_exit(pid, 5)
    _clear_gateway_stop_request(paths)
    command = _gateway_start_command(_gateway_start_options_from_args(args, workspace_root=agent.root))
    spawned_at = time.time()
    process = _spawn_gateway_process(paths, command, cwd=ROOT.parent)
    _write_gateway_start_files(paths, pid=process.pid, command=command, spawned_at=spawned_at)
    ready = _wait_for_gateway_start_ready(
        paths,
        process,
        timeout=_gateway_ready_budget_seconds(agent, getattr(args, "ready_timeout", None)),
        spawned_at=spawned_at,
    )
    print(f"gateway starting pid={process.pid}")
    print(f"state: {paths.state}")
    print(f"log: {paths.log}")
    if not ready:
        # 失败必须分型：超时（可能仍在启动）、子进程已退出、服务自身发布 failed 对用户呈现不同 reason，
        # 但退出码语义保持不变，仍是 2。
        outcome = wait_for_gateway_readiness(paths, 0.0, process=process, not_before=spawned_at)
        print("gateway started but did not become ready before timeout", file=sys.stderr)
        print(
            f"  readiness={outcome.state} reason={outcome.reason} pid={process.pid}",
            file=sys.stderr,
        )
        return 2
    return 0


# LLM: 必须修 2（9b 终审）+ g2bf2：凭据预检必须发生在任何启动副作用之前，且必须与服务端用同一份"准备凭据"逻辑——
#   _cmd_gateway_run_setup 会做启动恢复（中断请求重新排队、卡住的 attempt 恢复），恢复的回合会立即续跑（花 token、可能执行工具）；
#   起线程更在其后。上一版误用客户端的只读逻辑：配了 gateway_auth_token 时根本不读本机凭据（预检形同放行），
#   凭据缺失时也不生成（Gateway 永远起不来，违背"缺了就生成"）。现在复用 prepare_local_client_credential。
# 函数用途: 在原启动恢复和线程之前检查认证部署及准备G1；不安全配置先于凭据创建拒绝，坏G1不轮换。
def _preflight_required_local_credential(agent) -> None:
    from ..agent.gateway_parts.local_client_token import LocalClientCredentialError

    validate_configured_gateway_auth(getattr(agent, "config", None))
    try:
        prepare_local_client_credential(agent)
    except LocalClientCredentialError as exc:
        raise GatewayLocalCredentialRequired(exc.reason_code) from None


# LLM: 当前已导入安装根为唯一包根；仅移除包含同名包的外来路径，保留一般依赖，不清sys.modules或加载新代码。
# 函数用途: 清理Gateway延迟导入前可能被cwd或PYTHONPATH混入的另一份源码。
def _isolate_gateway_package_path() -> None:
    installed = Path(__file__).resolve().parents[2]
    retained = []
    for entry in sys.path:
        try:
            root = Path(entry or os.curdir).resolve()
            if root != installed and (root / "agent_py_agent").is_dir():
                continue
        except (OSError, ValueError, TypeError):
            pass
        retained.append(entry)
    sys.path[:] = retained


# LLM: 先清外来包根再写托管标记及构造Agent；不纠正已经被上层错误导入的包，子进程另以安全环境阻止cwd抢先。
#   --after-pid 由安全重启的旧进程传入：先等旧进程退出再启动恢复；planned_restart 收尾后交给接班进程或服务管理器。
# 生命周期锁和旧磁盘来源检查先于恢复及任务执行。
def cmd_gateway_run(args) -> int:
    from ..agent.common.runtime_manifest import refuse_free_threaded_tracemalloc

    # S0-4：PYTHONTRACEMALLOC / -X tracemalloc 在 GIL 关闭时会让多线程分配死锁；入口第一步、单线程阶段就停掉。
    refuse_free_threaded_tracemalloc()
    with restart_startup_timing():
        return _cmd_gateway_run_timed(args)


def _cmd_gateway_run_timed(args) -> int:
    with measure_restart_startup("import"):
        _isolate_gateway_package_path()
        from ..agent.observability.log_volume_rotation import install_daemon_log_rotation
        from .common import frozen_gateway_arguments
        from .gateway_log_stamp import install_gateway_log_timestamps

    # S5-A：容量画像先于冻结配置测得，§2.2 键的 auto 才能在配置边界按本机派生（否则只会取现值）。
    _initialize_capacity_profile()
    args = frozen_gateway_arguments(args)
    mark_hosting_gateway_process()
    _apply_sqlite_capacity_limits(getattr(args, "_gateway_frozen_config", None))
    _apply_core_resident_threads()
    _apply_capacity_auto(getattr(args, "_gateway_frozen_config", None))
    from ..agent.common.capacity_profile import gateway_hosted_scope

    _install_health_meters()

    install_daemon_log_rotation(os.environ.get("MY_AGENT_DAEMON_LOG_PATH"))
    install_gateway_log_timestamps(os.environ.get("MY_AGENT_DAEMON_LOG_PATH"))
    with measure_restart_startup("epoch_transfer"):
        predecessor_exited = wait_for_predecessor_exit(int(getattr(args, "after_pid", 0) or 0))
    from ..agent.gateway_parts.standalone_lifecycle import (
        StandaloneLifecycleUnavailable,
        standalone_lifecycle_guard,
    )
    from .common import cold_gateway_paths

    if not predecessor_exited:
        print(json.dumps({"ok": False, "error_code": "GATEWAY_PREDECESSOR_TIMEOUT"}), file=sys.stderr)
        return 2
    try:
        paths = cold_gateway_paths(args)
        with ExitStack() as stack:
            with measure_restart_startup("epoch_transfer"):
                lifecycle = stack.enter_context(standalone_lifecycle_guard(paths.root))
            # T6-02：托管作用域只在持有生命周期锁期间生效。ExitStack 后进先出，停机回调在锁释放之前跑完；
            #   拒绝启动（前任未退出、生命周期锁不可得）不进入托管作用域，也不跑停机回调。
            stack.enter_context(gateway_hosted_scope())
            from ..agent.gateway_parts.io import gateway_lock_retirement_scope
            from ..agent.gateway_parts.standalone_sources import require_standalone_sources

            require_standalone_sources(paths, lifecycle)
            # 此时仍可读取上代原停止状态，且原生命周期锁会持续覆盖本次服务和清理。
            stack.enter_context(gateway_lock_retirement_scope(
                paths, lifecycle, recheck_inventory=partial(recheck_stop_inventory, paths, args._gateway_frozen_config),
            ))
            with measure_restart_startup("db_open"):
                _heal_runtime_db_before_agent(args)
            with gateway_memory_tracing(getattr(args, "_gateway_frozen_config", None)) as memory_tracing:
                args._gateway_memory_trace = memory_tracing
                from ..agent.concurrency.work_item_pool import gateway_work_item_retirement
                from ..agent.llm_scale.gateway_transport_admission import (
                    gateway_transport_binding,
                )
                frozen = args._gateway_frozen_config
                with (
                    gateway_transport_binding(paths.root, getattr(frozen, 'gateway_llm_inflight_limit', 0)),
                    gateway_work_item_retirement(frozen),
                ):
                    return _run_standalone_gateway(args, lifecycle)
    except StandaloneLifecycleUnavailable as exc:
        print(json.dumps({"ok": False, "error_code": exc.error_code, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


def _heal_runtime_db_before_agent(args) -> None:
    """单例生命周期锁内、构建 Agent 前处理当前 owner 标记；健康路径不打开数据库。"""
    import sqlite3

    from ..agent.runtime_db.salvage import heal_runtime_db_at_startup
    from ..agent.runtime_db.schema import runtime_db_path
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.home_root import configured_home_root
    from ..agent.user_space.owner_resolver import owner_identity_from_config, resolve_owner_home
    from .common import apply_runtime_config_environment, load_config

    frozen = getattr(args, "_gateway_frozen_config", None)
    config = frozen if frozen is not None else apply_runtime_config_environment(load_config(args.config))
    owner = resolve_owner_home(home_paths(configured_home_root(config)).root, owner_identity_from_config(config))
    try:
        receipt = heal_runtime_db_at_startup(runtime_db_path(owner.home_dir))
    except (OSError, sqlite3.Error) as error:
        print(f"[gateway-run] runtime_db_salvage_deferred error={type(error).__name__}: {error}", file=sys.stderr)
        return
    if receipt is not None:
        print(f"[gateway-run] runtime_db_salvaged events_copied={receipt.events_copied} "
              f"events_error={receipt.events_error or '-'}", file=sys.stderr)


# LLM: 入口先调进程级GIL间隔；正常停止末端同锁记录stop-v1，不自证physicalquiet，旧宿主死亡由后继fresh核。
# 函数用途: 保持原认证、恢复、循环与收尾顺序，并保存本代真实身份。
def _run_standalone_gateway(args, lifecycle) -> int:
    _tune_gateway_gil_switch_interval()
    agent = make_agent(args)
    paths = gateway_paths(agent)
    paths.root.mkdir(parents=True, exist_ok=True)
    run_context = _gateway_run_context_from_args(_GatewayRunBuildRequest(agent, paths, args))
    # 凭据不可用必须先于恢复/线程退出；start() 仍复核同一 G1，防止预检后文件被替换。
    try:
        _preflight_required_local_credential(agent)
    except (GatewayLocalCredentialRequired, AuthConfigurationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for diagnostic in deployment_approval_migration_diagnostics(
        workspace_root=agent.root, home_root=agent.home_paths.root,
    ):
        print(format_config_parse_diagnostic(diagnostic), file=sys.stderr)
    restart_marker = take_restart_marker(paths)
    startup = getattr(run_context, "startup_recovery", None)
    try:
        requeued, pid = _cmd_gateway_run_setup(agent, paths, context=run_context, restart_marker=restart_marker)
    except BaseException:
        if startup is not None:
            startup.scan.close()
        raise
    cold_settled_ttl = _resolve_cold_start_settled_sweep_ttl(
        agent,
        args=args,
        restart_marker=restart_marker,
    )
    cold_ready_event = threading.Event()
    _attach_cold_start_settled_intent(
        run_context,
        ttl_seconds=cold_settled_ttl,
        ready_event=cold_ready_event,
    )
    http_port = getattr(agent.config, "gateway_port", 0) or 0
    try:
        stop_event, heartbeat_thread, request_thread, background_thread, http_server = _cmd_gateway_run_threads(
            GatewayThreadsRequest(
                context=run_context, requeued=requeued,
                failed=startup.failed if startup is not None else 0, http_port=http_port,
            ),
            **({"restart_marker": restart_marker} if restart_marker is not None else {}),
        )
    except Exception as exc:
        if startup is not None:
            startup.scan.close()
        if cold_ready_event is not None:
            cold_ready_event.set()
        _record_gateway_run_failed(paths, agent, pid, exc, context=run_context)
        return 2
    if cold_ready_event is not None:
        cold_ready_event.set()

    memory_tracing = getattr(args, "_gateway_memory_trace", None)
    memory_kwargs = {}
    if memory_tracing is not None:
        def memory_report():
            report = memory_tracing.report(owner_pool=getattr(agent, "_owner_pool", None))
            if report is None:
                return None
            return {"schema": "gateway-memory.v1", "pid": os.getpid(), "observed_at": time.time(), **report}
        memory_kwargs["memory_report"] = memory_report
    previous_signal_handlers = _install_gateway_signal_handlers(
        paths, _gateway_context_process_identity(run_context), **memory_kwargs,
    )
    exit_code = 0
    termination_status = "failed"
    termination_reason = "gateway run ended before termination was classified"
    termination_kind = ""
    cleanup_report: dict[str, object] = {}
    planned_marker = None
    final_proof_deadline = None
    restart_publish_deadline = None
    try:
        report = _run_gateway_service_loop(run_context, memory_tracing=memory_tracing)
        termination = _classify_gateway_service_return(run_context, report)
        if isinstance(report, dict):
            planned_marker = report.get("restart")
            final_proof_deadline = report.get("final_proof_deadline")
            restart_publish_deadline = report.get("restart_publish_deadline")
        termination_kind = termination.kind
        termination_status = termination.status
        termination_reason = termination.reason
        exit_code = termination.exit_code
        # Avoid doing a separate terminal write before signalling the workers.
        # Final checkpoint publication below owns the same generation CAS.
        if not (planned_marker and update_checkpoint_requested(planned_marker)):
            _record_gateway_service_termination(paths, agent, pid, termination, context=run_context)
        if exit_code:
            print(termination.reason, file=sys.stderr)
    except KeyboardInterrupt:
        _record_gateway_run_interrupted(paths, agent, pid, context=run_context)
        termination_status = "interrupted"
        termination_reason = "keyboard interrupt"
        exit_code = 130
    except Exception as exc:
        _record_gateway_run_failed(paths, agent, pid, exc, context=run_context)
        termination_status = "failed"
        termination_reason = f"{type(exc).__name__}: {exc}"
        print(str(exc), file=sys.stderr)
        exit_code = 2
    finally:
        if isinstance(stop_event, _GatewayHostStop):
            stop_event.planned_handover = termination_kind in {"planned_restart", "planned_update_stop"}
            if planned_marker and update_checkpoint_requested(planned_marker):
                stop_event.update_deadline = report["update_deadline"]
        cleanup_request = GatewayRunCleanupRequest(
            context=run_context, pid=pid, stop_event=stop_event, heartbeat_thread=heartbeat_thread,
            request_thread=request_thread, background_thread=background_thread, http_server=http_server,
            termination_status=termination_status, termination_reason=termination_reason,
        )
        with ExitStack() as shutdown:
            if isinstance(stop_event, _GatewayHostStop):
                if stop_event.planned_handover:
                    shutdown.callback(_restore_gateway_signal_handlers, previous_signal_handlers)
                shutdown.callback(_finish_deferred_http_stop, cleanup_request, stop_event)
            try:
                with ExitStack() as cleanup_scope:
                    if isinstance(stop_event, _GatewayHostStop) and stop_event.update_deadline is not None:
                        cleanup_scope.enter_context(gateway_terminal_cleanup_scope(deadline=stop_event.update_deadline))
                    cleanup_report = _cmd_gateway_run_cleanup(cleanup_request)
            except Exception as exc:
                # 清理自身失败不能沿显式强制策略放行；保留未知引用，仍进入最终incomplete裁决。
                from ..agent.concurrency.restart_gate import executing_tool_snapshot

                stop_event.set()
                termination_status, termination_reason, exit_code = "failed", "cleanup_failed", 2
                cleanup_report = {"status": "cleanup", "pid": pid, "drain_complete": False,
                    "cleanup_error": type(exc).__name__, "alive_threads": [],
                    "unresolved_operation_refs": executing_tool_snapshot(limit=None)}
            finally:
                if not isinstance(stop_event, _GatewayHostStop) or not stop_event.planned_handover:
                    _restore_gateway_signal_handlers(previous_signal_handlers)
            handover_result = (finalize_restart_cleanup(
                run_context, planned_marker, cleanup_report, proof_deadline=final_proof_deadline,
                publish_deadline=restart_publish_deadline,
            ) if planned_marker else None)
            if handover_result is not None:
                cleanup_report = {**cleanup_report, "cleanup_result": handover_result}
            if (not cleanup_report.get("drain_complete") or handover_result is not None) and not (
                (handover_result and handover_result.get("handover_allowed"))
                or (not planned_marker and cleanup_report.get("background_resume_refs"))
            ):
                if not (handover_result and handover_result.get("reason") == "restart_marker_publish_deadline"):
                    _record_gateway_drain_failure(paths, agent, pid, handover_result or cleanup_report, context=run_context)
                exit_code = 2
    if cleanup_report.get("surviving_background_sessions"):
        _record_surviving_background_sessions_state(paths, cleanup_report, context=run_context)
    if (termination_status == "stopped" and exit_code == 0 and cleanup_report.get("drain_complete")
            and not (planned_marker and update_checkpoint_requested(planned_marker))
            and not (handover_result and handover_result.get("forced_after_drain_timeout"))):
        try:
            # 已发表交接标记，附加盘点不可占满等待旧进程退出的时间。
            cutoff = time.monotonic() + SHUTDOWN_WAIT_SECONDS
            for limit in (restart_publish_deadline, getattr(stop_event, "cleanup_deadline", None)):
                if limit is not None:
                    cutoff = min(cutoff, limit)
            with gateway_terminal_cleanup_scope(deadline=cutoff):
                record_standalone_stop_observation(lifecycle, run_context, cleanup_report)
                record_standalone_stop(run_context, lifecycle, cleanup_report)
        except Exception as stop_obs_exc:
            logging.getLogger(__name__).warning("gateway stop observation failed: %s", stop_obs_exc)
    if termination_kind == "planned_restart" and exit_code == 0 and handover_result and handover_result.get("handover_allowed"):
        command = _gateway_start_command(_gateway_start_options_from_args(args, workspace_root=agent.root))
        spawned_at = 0.0

        def spawn_successor(successor):
            nonlocal spawned_at
            spawned_at = time.time()
            return _spawn_gateway_process(paths, successor, cwd=ROOT.parent)

        exit_code = hand_over_to_successor(
            run_context,
            pid=pid,
            command=command,
            spawn=spawn_successor,
            write_start_files=lambda new_pid, successor: _write_gateway_start_files(
                paths, pid=new_pid, command=successor, spawned_at=spawned_at),
        )
    return exit_code


# LLM: RF-W6：实现已移到轻量模块 gateway_status_command（CLI 路由直接指向它，不再导入本模块）。此处保留同名入口，
#   用本模块里的 make_lightweight_cli_agent_context/make_agent/gateway_paths 绑定调用同一实现，原有对本模块的
#   导入和替换照常生效。
# 函数用途: 兼容入口：按本模块的依赖绑定打印 Gateway 状态。
def cmd_gateway_status(args) -> int:
    return run_gateway_status(args, context_factory=make_lightweight_cli_agent_context,
                              agent_factory=make_agent, paths_for=gateway_paths)


# LLM: 写停止请求前先经托管自停闸；目标只来自 pid 文件的运行中记录，--kill 与 restart 都不能绕过。
#   托管后台进程不随 Gateway 退出而停止（生产部署依赖这一点），因此这里默认只列出本 gateway 登记且仍在运行
#   的后台进程；只有显式 --stop-background 才走既有资源停止路径把它们一并停掉。
# 函数用途: 请求正在运行的 Gateway 中断在跑回合后退出，超时默认强制结束（--kill 仅为兼容参数）；按显式要求停止遗留后台资源。
# LLM: 只有 argparse 的显式布尔 drain=True 才走原两阶段排空，缺字段或其它对象不能成为控制指令。
# 函数用途: 显式 drain 先完成原两阶段排空再停止，遗留后台清理仍沿原入口。 修改需同步原控制、恢复或权限测试。
# LLM: 轻上下文保留原owner/path/进程身份与显式后台停止合同，不构造业务Agent或改变自停防线。
# 函数用途: 沿原身份门停止所选Gateway，不为控制命令启动闲置MCP。
def cmd_gateway_stop(args) -> int:
    started_at = time.monotonic()
    checkpoint = getattr(args, "update", False) is True
    if checkpoint and any(getattr(args, key, False) is True for key in ("kill", "drain", "stop_background")):
        print("更新交接不能与强停、排空或停止后台进程合用。", file=sys.stderr)
        return 2
    if getattr(args, "settled_only", False) is True and getattr(args, "stop_background", False) is not True:
        print(
            "参数冲突：--settled-only 不能单独使用；如需仅停止已明确终态的遗留后台进程，"
            "请执行：`my-agent gateway stop --stop-background --settled-only`",
            file=sys.stderr,
        )
        return 2
    args._defer_mcp_connect = True
    agent = make_lightweight_cli_agent_context(args, factory=make_agent)
    paths = gateway_paths(agent)
    if checkpoint:
        from .gateway_restart_handover import checkpoint_stop_for_update

        pid = get_running_pid(paths.pid, cleanup_stale=False)
        if not pid or refuse_stopping_hosting_gateway(pid):
            print("未确认可交接的 Gateway，未切换版本。", file=sys.stderr)
            return 2
        return checkpoint_stop_for_update(
            agent, paths, pid, started_at=started_at, timeout=getattr(args, "timeout", None),
        )
    background = _background_processes_for_stop(agent)
    pid = get_running_pid(paths.pid)
    if not pid:
        remove_pid_file_if_owned(paths.pid)
        print("gateway 未在运行")
        return _report_background_processes(args, agent, background)
    if refuse_stopping_hosting_gateway(pid):
        return 2

    if getattr(args, "drain", False) is True:
        from .gateway_restart_handover import safe_stop_for_update
        code = safe_stop_for_update(agent, paths, pid)
        return _report_background_processes(args, agent, background) if code == 0 else code

    stop_payload = write_targeted_gateway_stop_request(
        paths.pid,
        paths.stop_request,
        reason=args.reason or "user stop",
        target_pid=pid,
        source="gateway_cli",
    )
    if stop_payload is None:
        print(f"gateway stop target unavailable pid={pid}", file=sys.stderr)
        return 2
    print(render_drain_progress("exiting"), flush=True)
    timeout = args.timeout if args.timeout is not None else agent.config.gateway_stop_timeout
    if wait_for_pid_exit(pid, timeout):
        print(f"gateway stopped pid={pid}")
        return _report_background_processes(args, agent, background)
    # 默认果断停止：超时即升级强制结束，不因省略 --kill 把 Gateway 留在运行态；--kill 仅作兼容参数保留。
    if _force_kill_gateway(agent, paths, pid):
        return _report_background_processes(args, agent, background)
    print(f"gateway stop requested but still running pid={pid}", file=sys.stderr)
    return 2


# LLM: 默认只打印结构化事实（所属 task/run、pid、启动时间），不改任何资源；--stop-background 才走
#   既有资源停止路径，并只对本 gateway 登记的那批进程生效。停止失败按非零退出码报告，不谎报已停。
# 函数用途: 列出（并按显式要求停止）本 gateway 登记的遗留后台进程，返回退出码。
def _report_background_processes(args, agent, background: tuple[list, list]) -> int:
    if getattr(args, "settled_only", False) is True and getattr(args, "stop_background", False) is not True:
        print(
            "参数冲突：--settled-only 必须与 --stop-background 同用，"
            "请执行：`my-agent gateway stop --stop-background --settled-only`",
            file=sys.stderr,
        )
        return 2
    processes, errors = background
    if not processes and not errors:
        return 0
    print(f"仍在运行的后台进程：{len(processes)} 个（Gateway 退出不会停止它们）")
    for facts in processes:
        owner = facts.get("root_task_id") or facts.get("run_id") or facts.get("thread_id") or "unknown"
        print(json.dumps({
            "session_id": facts.get("session_id"),
            "owner": owner,
            "pid": facts.get("pid"),
            "started_at": facts.get("started_at"),
            "status": facts.get("status"),
        }, ensure_ascii=False, sort_keys=True))
    for error in errors:
        print(json.dumps({"kind": "record_load_error", "detail": error}, ensure_ascii=False, sort_keys=True))
    if not getattr(args, "stop_background", False):
        print("以上进程默认保留；如需一并停止，重新执行并加 --stop-background")
        return 0
    if getattr(args, "settled_only", False) is True:
        return _stop_settled_background_processes(agent)
    results = stop_background_processes(
        _background_store_root(agent),
        processes,
        timeout_seconds=float(getattr(args, "background_timeout", None) or DEFAULT_BACKGROUND_STOP_TIMEOUT_SECONDS),
    )
    failed = [row for row in results if not row["stopped"]]
    for row in results:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    if failed:
        print(f"有 {len(failed)} 个后台进程未确认停止", file=sys.stderr)
        return 2
    print(f"已停止 {len(results)} 个遗留后台进程")
    return 0


def _gateway_owner_home(agent) -> str:
    return str(getattr(getattr(agent, "home_paths", None), "owner_home_dir", "") or "").strip()


def _stop_settled_background_processes(agent) -> int:
    owner_home = _gateway_owner_home(agent) or str(getattr(agent, "root", "") or "")
    report = freeze_settled_leftover_processes(
        owner_home,
        store_root=_background_store_root(agent),
        config=getattr(agent, "config", None),
    )
    active_rows = report["active_processes"]
    settled_rows = report["settled_processes"]
    unknown_rows = report["unknown_processes"]
    stopped_rows = report["stopped_processes"]
    print(
        f"已按三态核验遗留后台进程：active={len(active_rows)}（保留），"
        f"settled={len(settled_rows)}，unknown={len(unknown_rows)}（保留）"
    )
    for row in (*active_rows, *settled_rows, *unknown_rows):
        owner = row.get("root_task_id") or row.get("run_id") or row.get("thread_id") or "unknown"
        row_summary = {
            "classification": row.get("classification"),
            "session_id": row.get("session_id"),
            "owner": owner,
            "pid": row.get("pid"),
            "reason": row.get("reason") or "",
        }
        if "stopped" in row:
            row_summary["stopped"] = bool(row["stopped"])
        print(json.dumps(row_summary, ensure_ascii=False, sort_keys=True))
    failed = [row for row in stopped_rows if not row.get("stopped")]
    if failed:
        print(f"有 {len(failed)} 个已终态后台进程未确认停止", file=sys.stderr)
        return 2
    stopped_count = sum(1 for row in stopped_rows if row.get("stopped"))
    print(f"已停止 {stopped_count} 个已终态遗留后台进程（保留 active={len(active_rows)}、unknown={len(unknown_rows)}）")
    return 0


def _discover_cold_start_owner_targets(agent) -> list[tuple[str, str | None]]:
    """发现冷启动清扫需要检查的规范 owner 目录（含主 owner、普通本地用户及通道用户/群组）。"""
    from ..agent.user_space.owner_resolver import OwnerIdentity

    targets: list[tuple[str, str | None]] = []
    seen: set[Path] = set()
    primary = _gateway_owner_home(agent)
    if primary:
        resolved = Path(primary).expanduser().resolve(strict=False)
        seen.add(resolved)
        targets.append((str(resolved), _background_store_root(agent)))
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    if home_root:
        root_path = Path(home_root).expanduser()
        for pattern in ("owners/local/*", "owners/providers/*/users/*", "owners/providers/*/groups/*"):
            try:
                matches = sorted(root_path.glob(pattern))
            except OSError:
                continue
            for cand in matches:
                try:
                    cur = root_path
                    has_symlink = False
                    for part in cand.relative_to(root_path).parts:
                        cur = cur / part
                        if cur.is_symlink():
                            has_symlink = True
                            break
                    if has_symlink or not cand.is_dir():
                        continue
                except (OSError, ValueError):
                    continue
                if pattern == "owners/local/*":
                    if cand.name != "main":
                        try:
                            if OwnerIdentity.local_user(cand.name).owner_id != cand.name:
                                continue
                        except ValueError:
                            continue
                elif cand.name.startswith(".") or cand.parent.parent.name.startswith("."):
                    continue
                resolved = cand.expanduser().resolve(strict=False)
                if resolved not in seen:
                    seen.add(resolved)
                    targets.append((str(resolved), None))
    return targets


def _resolve_cold_start_settled_sweep_ttl(
    agent,
    *,
    args=None,
    restart_marker=None,
) -> int:
    if restart_marker is not None:
        return 0
    if args is not None and int(getattr(args, "after_pid", 0) or 0) > 0:
        return 0
    config = getattr(agent, "config", None)
    return max(0, int((getattr(config, "background_process_settled_ttl_seconds", 0) if config is not None else 0) or 0))


def _attach_cold_start_settled_intent(
    context,
    *,
    ttl_seconds: int,
    ready_event: threading.Event | None,
) -> None:
    for attr, value in (
        ("cold_start_settled_ttl_seconds", max(0, int(ttl_seconds or 0))),
        ("cold_start_ready_event", ready_event),
    ):
        try:
            setattr(context, attr, value)
        except (AttributeError, TypeError):
            try:
                object.__setattr__(context, attr, value)
            except (AttributeError, TypeError):
                pass


# 函数用途: 按单步配额渐进巡检各 owner 已终态超期的遗留后台进程，全部完成后记录一次总结事件。
def run_cold_start_settled_sweep_step(
    agent,
    state: dict[str, object],
    *,
    ttl_seconds: int,
    max_owners_per_tick: int = 8,
    slice_ms: int = 200,
    stop_event: threading.Event | None = None,
) -> bool:
    resolved_ttl = max(0, int(ttl_seconds or 0))
    if resolved_ttl <= 0:
        state["done"] = True
        return True
    if state.get("done"):
        return True

    if not state.get("initialized"):
        state["initialized"] = True
        state["targets"] = _discover_cold_start_owner_targets(agent)
        state["cursor"] = 0
        state["totals"] = {
            "active": 0,
            "settled": 0,
            "stopped": 0,
            "deferred_settled": 0,
            "stop_failed": 0,
            "unknown": 0,
        }
        state["errors"] = []

    raw_targets = state.get("targets")
    targets: list[tuple[str, str | None]] = list(raw_targets) if isinstance(raw_targets, (list, tuple)) else []
    cursor = int(state.get("cursor", 0) or 0)
    raw_totals = state.get("totals")
    totals: dict[str, int] = raw_totals if isinstance(raw_totals, dict) else {}
    raw_errors = state.get("errors")
    errors: list[dict[str, str]] = raw_errors if isinstance(raw_errors, list) else []

    deadline = (time.monotonic() + (slice_ms / 1000.0)) if slice_ms > 0 else None
    processed = 0
    while cursor < len(targets):
        if stop_event is not None and stop_event.is_set():
            state["cursor"] = cursor
            return False
        if processed > 0:
            if max_owners_per_tick > 0 and processed >= max_owners_per_tick:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
        owner_home, store_root = targets[cursor]
        try:
            report = freeze_settled_leftover_processes(
                owner_home,
                min_settled_age_seconds=resolved_ttl,
                store_root=store_root,
                config=getattr(agent, "config", None),
            )
            for key, value in (report.get("counts") or {}).items():
                if key in totals:
                    totals[key] += int(value or 0)
        except Exception as exc:  # noqa: BLE001 冷启动巡检异常只记录结构化原因，不阻塞启动
            errors.append({"owner_home": owner_home, "error_type": type(exc).__name__})
        cursor += 1
        processed += 1
        state["cursor"] = cursor

    if cursor < len(targets):
        return False

    state["done"] = True
    sweep_summary: dict[str, object] = {
        "ttl_seconds": resolved_ttl,
        **totals,
        "errors": list(errors),
        "updated_at": time.time(),
    }
    state["sweep_summary"] = sweep_summary
    try:
        print(
            "[gateway-settled-background-sweep] " + json.dumps(
                {"ttl_seconds": resolved_ttl, **totals, "error_count": len(errors)}, sort_keys=True,
            ),
            flush=True,
        )
    except Exception as exc:
        _print_gateway_loop_error("gateway_settled_background_sweep_log_failed", "maintenance", exc)
    return True


# LLM: 托管后台进程登记表的地址只由产品那一个函数决定（同一 owner 的家目录+工作区），
#   这里不另写第二套推导，避免列出/停止落在与写入不同的目录。
# 函数用途: 返回本 gateway owner 的托管后台进程登记表根目录。
def _background_store_root(agent) -> str:
    home = _gateway_owner_home(agent)
    return background_store_root(getattr(agent, "root", ""), home)


# LLM: 只读一次登记表供停止后的报告复用，不在失败路径重复扫描；读取异常按空结果 + 错误列表返回。
# 函数用途: 取本 gateway owner 仍在运行的后台进程事实与读取错误。
def _background_processes_for_stop(agent) -> tuple[list, list]:
    try:
        return list_running_background_processes(_background_store_root(agent))
    except Exception as exc:
        return [], [runtime_error_report(exc, context="gateway.stop.background_processes")]


# LLM: 保持原CLI的TERM/等待语义，仅将killed投影改为原子发布；不把此名称当SIGKILL升级入口。
# 函数用途: 沿旧CLI强停收尾路径发布退出状态。
def _force_kill_gateway(agent, paths: GatewayPaths, pid: int) -> bool:
    terminate_pid(pid)
    if not wait_for_pid_exit(pid, 5):
        return False
    write_json_file_atomic(paths.state, {"status": "killed", "pid": pid, "stopped_at": time.time()})
    try:
        paths.pid.unlink()
    except OSError:
        pass
    print(f"gateway killed pid={pid}")
    return True


# 重启就绪预算优先使用显式 --ready-timeout。
# 没给就用 --timeout（用户把 --timeout 理解成"整个重启最多等多久"），都没给才落配置默认值。
# 禁止让 start 段永远只等内置 3 秒——那会把"仍在启动"误报成启动失败。
# 函数用途: 重启 gateway，并把就绪等待预算透传给 start 段。
# LLM: 默认果断先停后起：停止段带 kill=True、stop_background=False（保留托管后台进程），被中断的回合交给新进程
#   启动恢复自动续跑；只有显式布尔 --drain 且未给 --force 才走安全重启（gateway_restart_handover.safe_restart_from_cli），
#   Gateway 未运行时它返回 None 再落到启动。--force 保留为兼容参数，与默认相同。托管自停闸由 cmd_gateway_stop 把守。
#   改动须同步 test_gateway_commands.py 与 test_gateway_safe_restart.py。
# 函数用途: 终端重启 Gateway：默认立即先停后起，--drain 先排空再换进程。
def cmd_gateway_restart(args) -> int:
    args._defer_mcp_connect = True
    from .common import frozen_gateway_arguments

    args = frozen_gateway_arguments(args)
    agent = make_lightweight_cli_agent_context(args, factory=make_agent)
    paths = gateway_paths(agent)
    if _refuse_retired_gateway_replacement(paths):
        return 2
    if getattr(args, "drain", False) is True and getattr(args, "force", False) is not True:
        safe_code = safe_restart_from_cli(agent, paths)
        if safe_code is not None:
            return safe_code
    stop_args = argparse.Namespace(
        config=args.config,
        timeout=args.timeout,
        kill=True,
        reason="gateway restart",
        # 重启不隐式停止后台资源：重启是设计上保留后台进程的场景，只有用户显式要求才停。
        stop_background=False,
        background_timeout=None,
    )
    stop_code = cmd_gateway_stop(stop_args)
    if stop_code not in {0}:
        return stop_code
    explicit_ready = getattr(args, "ready_timeout", None)
    start_args = argparse.Namespace(
        config=args.config,
        force=True,
        ready_timeout=explicit_ready if explicit_ready is not None else args.timeout,
    )
    return cmd_gateway_start(start_args)


# LLM: 保留原规范日志地址及当前代读取，只解析轻上下文，不初始化Agent或业务存储。
# 函数用途: 查看原Gateway日志，不为只读命令启动MCP。
def cmd_gateway_logs(args) -> int:
    args._defer_mcp_connect = True
    agent = make_lightweight_cli_agent_context(args, factory=make_agent)
    paths = gateway_paths(agent)
    if not paths.log.exists():
        print("没有日志文件")
        return 1
    lines = _current_gateway_log_lines(paths.log, args.lines or 50)
    for line in lines:
        print(line)
    return 0


def _current_gateway_log_lines(path: Path, line_count: int) -> list[str]:
    lines = tail_lines(path, 0)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("[gateway-run] status=starting"):
            lines = lines[index:]
            break
    if line_count <= 0:
        return lines
    return lines[-line_count:]


__all__ = [
    "cmd_gateway_install",
    "cmd_gateway_start",
    "cmd_gateway_status",
    "cmd_gateway_stop",
    "cmd_gateway_restart",
    "cmd_gateway_logs",
    "cmd_gateway_uninstall",
    "cmd_gateway_run",
    "gateway_running",
    "get_running_pid",
    "gateway_paths",
    "make_agent",
    "read_json_file",
    "read_pid_record",
    "remove_pid_file_if_owned",
    "terminate_pid",
    "wait_for_gateway_running",
    "gateway_request_counts",
    "install_service",
    "uninstall_service",
    "_gateway_heartbeat_loop",
    "_gateway_request_loop",
    "_gateway_background_main_loop",
    "_write_gateway_heartbeat",
    "_gateway_ready_for_pid",
    "_record_is_current_generation",
    "wait_for_gateway_readiness",
    "run_cold_start_settled_sweep_step",
]
