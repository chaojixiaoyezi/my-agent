"""后台启动端只负责身份、子进程与就绪观察，不在短命父进程再加载一次服务端。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from ..agent.common.process_spawn import (
    AGENT_COMMAND_ENV,
    RUNNER_SUBPROCESS_ENV,
    TOOL_DEADLINE_MARGIN_SECONDS_ENV,
    TOOL_DEADLINE_UNIX_ENV,
    spawn_popen,
)
from ..agent.gateway_parts import daemon_control, daemon_metadata
from ..agent.gateway_parts.daemon_control import (
    build_process_identity,
    seed_gateway_pid_record,
    write_targeted_gateway_stop_request,
)
from ..agent.gateway_parts.daemon_control import (
    get_running_pid as get_running_pid,
)
from ..agent.gateway_parts.daemon_control import (
    read_pid_record as read_pid_record,
)
from ..agent.gateway_parts.io import read_json_snapshot
from ..agent.gateway_parts.paths import GatewayPaths
from ..agent.gateway_parts.paths import gateway_paths as gateway_paths
from ..agent.gateway_parts.process_control import (
    is_pid_alive as is_pid_alive,
)
from ..agent.gateway_parts.process_control import (
    terminate_pid as terminate_pid,
)
from ..agent.gateway_parts.process_control import (
    wait_for_pid_exit as wait_for_pid_exit,
)
from ..agent.gateway_parts.status_rendering import wait_for_gateway_readiness
from .common import ROOT
from .common import make_agent as make_agent
from .common import make_lightweight_cli_agent_context as make_lightweight_cli_agent_context
from .gateway_host_guard import HOSTING_GATEWAY_PID_ENV, refuse_gateway_command
from .gateway_host_guard import refuse_stopping_hosting_gateway as refuse_stopping_hosting_gateway
from .models import GatewayStartOptions


def _gateway_start_options_from_args(args, *, workspace_root: str | Path = "") -> GatewayStartOptions:
    return GatewayStartOptions(
        config=Path(args.config),
        workspace_root=str(workspace_root or ""),
    )


def _clear_gateway_stop_request(paths, identity, payload) -> None:
    """启动者仅撤销自己实际消费的请求，父进程不清空其他代次的信箱。"""
    daemon_control.remove_gateway_stop_request_if_owned(paths.stop_request, identity, expected=payload)


# LLM: CLI start/restart writes the same target-bound stop contract as HTTP, supervisor, and
# signals. Never restore a presence-only marker that can terminate the successor process.
# 函数用途: 向指定的当前 Gateway 进程写入一份不会串到下次启动的停止请求。
def _write_gateway_stop_request(
    paths: GatewayPaths,
    *,
    reason: str,
    target_pid: int | None = None,
    expected_identity: dict | None = None,
) -> dict[str, object] | None:
    return write_targeted_gateway_stop_request(
        paths.pid,
        paths.stop_request,
        reason=reason,
        target_pid=target_pid,
        source="gateway_cli",
        expected_identity=expected_identity,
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
    from ..agent.io.bounded_process_log import BOUNDED_STDIO_LIMIT_ENV, BOUNDED_STDIO_PATH_ENV
    from ..agent.path_access_policy import HOST_STATE_READ_ONLY_ENV

    creationflags, start_new_session = _gateway_popen_options()
    environment = strip_free_threaded_tracemalloc(
        {**os.environ, "PYTHONSAFEPATH": "1", "MY_AGENT_DAEMON_LOG_PATH": str(paths.log)})
    for name in (AGENT_COMMAND_ENV, HOST_STATE_READ_ONLY_ENV, HOSTING_GATEWAY_PID_ENV, RUNNER_SUBPROCESS_ENV,
                 TOOL_DEADLINE_UNIX_ENV, TOOL_DEADLINE_MARGIN_SECONDS_ENV, BOUNDED_STDIO_PATH_ENV, BOUNDED_STDIO_LIMIT_ENV):
        environment.pop(name, None)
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
    seed_gateway_pid_record(paths.pid, build_process_identity(pid, gateway=True), command, spawned_at)


# 函数用途: 网关开门以前要忙几分钟时，把它自己报的进展显示给正在等的人；同一句只显示一次。
class _StartingProgress:
    def __init__(self, paths: GatewayPaths, pid: int):
        self._paths, self._pid, self._shown = paths, pid, ""

    def show(self, _readiness: object) -> None:
        heartbeat = read_json_snapshot(self._paths.heartbeat, context="gateway.start.progress").payload
        note = heartbeat.get("starting_note")
        if heartbeat.get("pid") == self._pid and isinstance(note, str) and note not in ("", self._shown):
            print(note, flush=True)
            self._shown = note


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
        on_observation=_StartingProgress(paths, process.pid).show,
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


def set_aside_records_of_gone_gateway(paths) -> None:
    """终端命令先试取生命周期锁。取得到就证明没有 Gateway 在运行，读不出或无法核验的记录由持锁者处理，不再挡住启动。

    取不到说明确有服务在运行；旧多进程记录也不在这里放行。两种情况都原样留给随后的检查给出原因。
    """
    from ..agent.gateway_parts.standalone_lifecycle import (
        StandaloneLifecycleUnavailable,
        standalone_lifecycle_guard,
    )
    from ..agent.gateway_parts.standalone_sources import require_standalone_sources

    if not paths.root.is_dir():
        return
    try:
        # 与新进程同一次序：先占启动槽再取生命周期锁，正在启动的子进程只会短暂等待，不会误判为已有持锁者。
        with daemon_control.gateway_start_slot(paths.pid) as inspect_slot, standalone_lifecycle_guard(paths.root) as lifecycle:
            require_standalone_sources(paths, lifecycle)
            running, _ = inspect_slot(lifecycle)
            if running is None:
                paths.pid.unlink(missing_ok=True)
    except (StandaloneLifecycleUnavailable, daemon_control.GatewayStartUnverified):
        return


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


def _report_existing(paths, pid, record):
    status = "正在启动" if record and record.get("status") == "starting" else "已在运行"
    print(f"gateway {status} pid={pid}")
    print(f"status: {paths.state}")
    if record:
        print(f"start_time: {record.get('start_time')}")
    return 0


def cmd_gateway_start(args) -> int:
    return run_gateway_start(args, sys.modules[__name__])


def run_gateway_start(args, cli) -> int:
    """轻命令与宿主内重启共用原启动顺序；宿主仍提供自己的依赖和进程观察。"""
    from .common import frozen_gateway_arguments

    if refuse_gateway_command():
        return 2
    args = frozen_gateway_arguments(args)
    agent = cli.make_lightweight_cli_agent_context(args, factory=cli.make_agent)
    paths = cli.gateway_paths(agent)
    set_aside_records_of_gone_gateway(paths)
    if args.force and cli._refuse_retired_gateway_replacement(paths):
        return 2
    paths.root.mkdir(parents=True, exist_ok=True)
    snapshot = cli.read_pid_record(paths.pid) if args.force else None
    pid = cli.get_running_pid(paths.pid, cleanup_stale=False)
    if pid:
        record = cli.read_pid_record(paths.pid) or {}
        if args.force and cli.refuse_stopping_hosting_gateway(pid):
            return 2
        if not args.force or record.get("status") == "starting":
            return _report_existing(paths, pid, record)
        if record != (snapshot or {}):
            print("启动记录已变化，已保留新记录，未强制重启。可稍后重试或取消。", file=sys.stderr)
            return 2
        bound = daemon_metadata.complete_process_identity(record)
        withdrawn = not record and not os.path.lexists(paths.pid)
        if not withdrawn and (not bound or bound["pid"] != pid or not cli._write_gateway_stop_request(
            paths, reason="force restart before start", target_pid=pid, expected_identity=bound,
        )):
            print("无法确认原服务身份，已保留原记录，未强制重启。可稍后重试或取消。", file=sys.stderr)
            return 2
        if not cli.wait_for_pid_exit(pid, agent.config.gateway_stop_timeout):
            current = cli.read_pid_record(paths.pid) or {}
            if bound and current == record and daemon_metadata.process_identity_is_live(bound) is True:
                cli.terminate_pid(pid)
            if not cli.wait_for_pid_exit(pid, 5):
                print("未确认原服务退出，未启动新进程。可继续等待或取消本次重启。", file=sys.stderr)
                return 2
    command = cli._gateway_start_command(cli._gateway_start_options_from_args(args, workspace_root=agent.root))
    with daemon_control.gateway_start_slot(paths.pid) as inspect_slot:
        try:
            existing, publish = inspect_slot()
        except daemon_control.GatewayStartUnverified as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if existing:
            return _report_existing(paths, existing["pid"], existing)
        spawned_at = time.time()
        process = cli._spawn_gateway_process(paths, command, cwd=ROOT.parent)
        publish(daemon_control.gateway_seed_record(build_process_identity(process.pid, gateway=True), command, spawned_at))
    ready = cli._wait_for_gateway_start_ready(
        paths,
        process,
        timeout=cli._gateway_ready_budget_seconds(agent, getattr(args, "ready_timeout", None)),
        spawned_at=spawned_at,
    )
    print(f"gateway starting pid={process.pid}")
    print(f"state: {paths.state}")
    print(f"log: {paths.log}")
    if not ready:
        # 失败必须分型：超时（可能仍在启动）、子进程已退出、服务自身发布 failed 对用户呈现不同 reason，
        # 但退出码语义保持不变，仍是 2。
        outcome = cli.wait_for_gateway_readiness(paths, 0.0, process=process, not_before=spawned_at)
        print("gateway started but did not become ready before timeout", file=sys.stderr)
        print(
            f"  readiness={outcome.state} reason={outcome.reason} pid={process.pid}",
            file=sys.stderr,
        )
        return 2
    return 0
