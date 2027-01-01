"""后台启动端只负责身份、子进程与就绪观察，不在短命父进程再加载一次服务端。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from ..agent.common.json_io import write_private_text_file_atomic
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
from ..agent.gateway_parts.status_rendering import (
    REASON_GATEWAY_START_TIMEOUT,
    StartupProgress,
    gateway_readiness,
    read_startup_snapshot,
    wait_for_gateway_readiness,
)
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


def _startup_stop_request(paths, identity):
    """启动者与加入者都只认完整的同代目标，旧的无目标请求不参与启动判断。"""
    if paths.stop_request.exists():
        request = read_startup_snapshot(paths.stop_request, context="gateway.start.stop_request").payload
        target = daemon_metadata.complete_process_identity(request.get("target_process"))
        if target and target == identity:
            return request
    return None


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
    seed_gateway_pid_record(paths.pid, build_process_identity(pid), command, spawned_at)


def _wait_for_gateway_start_ready(paths: GatewayPaths, process, *, timeout: float, spawned_at: float = 0.0,
                                  follow_startup: bool = False) -> bool:
    progress = StartupProgress()
    outcome = wait_for_gateway_readiness(
        paths, timeout, process=process, not_before=spawned_at, follow_startup=follow_startup,
        on_observation=lambda view: progress.show(view.starting),
    )
    if not outcome.ready:
        if outcome.reason == REASON_GATEWAY_START_TIMEOUT:
            print("等待超时，网关仍在启动，无需再次启动。可用 my-agent gateway status 查看。", file=sys.stderr)
        else:
            print("gateway started but did not become ready before timeout", file=sys.stderr)
        print(f"  readiness={outcome.state} reason={outcome.reason} pid={outcome.pid}", file=sys.stderr)
    return outcome.ready


# 未观察到本代启动前采用原配置。显式时限从开始等待算起，不随进展延期。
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


# measured: 值守程序一秒看一次条子，起进程前还要核对配置；容器里一到两秒就能看到新网关，慢盘留足余量。
_SUPERVISOR_ANSWER_SECONDS = 15.0


def _runs_inside_a_service() -> bool:
    """本命令跑在某个 systemd 服务里（例如 systemd-run 的临时服务）。登录终端属于 scope，不算。"""
    try:
        groups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except FileNotFoundError:
        # absent: 只有 Linux 有这个文件，别的系统也没有“服务结束就清掉里面所有进程”这回事。
        return False
    units = [part for part in groups.replace("\n", "/").split("/") if part.endswith((".service", ".scope"))]
    return bool(units) and units[-1].endswith(".service")


def _ask_supervisor_to_start(cli, paths, config) -> None:
    """命令跑在系统服务里时，请活着的值守程序起网关，等到新网关的登记出现为止。

    服务一结束，系统会清掉它里面的所有进程，由命令自己起的网关也在内。在终端里起的不受影响，
    仍由命令自己起，带着终端的代理和路径。值守程序没空时收回条子照旧自己起：启动槽保证只会起出一个。
    """
    from ..agent.gateway_parts.supervisor import read_maintenance_lock

    if not _runs_inside_a_service():
        return
    supervisor = cli.read_pid_record(paths.supervisor_pid) or {}
    if (supervisor.get("takes_start_request_for") != str(Path(config).expanduser().resolve())
            or daemon_metadata.process_identity_is_live(supervisor) is not True
            or read_maintenance_lock(paths) is not None):
        return
    write_private_text_file_atomic(paths.start_request, "")
    deadline = time.monotonic() + _SUPERVISOR_ANSWER_SECONDS
    while time.monotonic() < deadline and not cli.get_running_pid(paths.pid, cleanup_stale=False):
        # measured: 只在启动这几秒里看，一次读一个小文件。
        time.sleep(0.1)
    paths.start_request.unlink(missing_ok=True)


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
    requested = getattr(args, "ready_timeout", None)

    def existing_gateway(pid, record):
        starting = record.get("status") == "starting" or gateway_readiness(paths).starting
        if starting and not _startup_stop_request(paths, daemon_metadata.complete_process_identity(record)):
            return _await_start(cli, agent, paths, requested, pid)
        return _report_existing(paths, pid, record)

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
            return existing_gateway(pid, record)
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
    _ask_supervisor_to_start(cli, paths, args.config)
    with daemon_control.gateway_start_slot(paths.pid) as inspect_slot:
        try:
            existing, publish = inspect_slot()
        except daemon_control.GatewayStartUnverified as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if not existing:
            spawned_at = time.time()
            process = cli._spawn_gateway_process(paths, command, cwd=ROOT.parent)
            publish(daemon_control.gateway_seed_record(build_process_identity(process.pid), command, spawned_at))
    if existing:
        return existing_gateway(existing["pid"], existing)
    return _await_start(cli, agent, paths, requested, process.pid, process, spawned_at)


def _await_start(cli, agent, paths, requested, pid, process=None, spawned_at=0.0):
    ready = cli._wait_for_gateway_start_ready(
        paths, process, timeout=cli._gateway_ready_budget_seconds(agent, requested),
        spawned_at=spawned_at, follow_startup=requested is None,
    )
    print(f"gateway starting pid={pid}")
    print(f"state: {paths.state}")
    print(f"log: {paths.log}")
    return 0 if ready else 2
