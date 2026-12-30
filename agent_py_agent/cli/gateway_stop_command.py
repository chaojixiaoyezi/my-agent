"""普通停机只解析本代服务的身份与路径。显式交接、资源处置才加载完整宿主。"""
from __future__ import annotations

import math
import sys
import time
from pathlib import Path

from ..agent.common.nofollow_fs import read_bytes_beneath
from ..agent.common.strict_json import load_strict_json
from ..agent.gateway_parts import daemon_control, daemon_metadata
from ..agent.gateway_parts.daemon_control import (
    get_running_pid as get_running_pid,
)
from ..agent.gateway_parts.daemon_control import (
    write_targeted_gateway_stop_request as write_targeted_gateway_stop_request,
)
from ..agent.gateway_parts.gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from ..agent.gateway_parts.paths import gateway_paths as gateway_paths
from ..agent.gateway_parts.process_control import (
    terminate_pid as terminate_pid,
)
from ..agent.gateway_parts.process_control import (
    wait_for_pid_exit as wait_for_pid_exit,
)
from ..agent.gateway_parts.status_rendering import render_drain_progress
from .common import make_agent as make_agent
from .common import make_lightweight_cli_agent_context as make_lightweight_cli_agent_context
from .gateway_host_guard import refuse_gateway_command
from .gateway_host_guard import refuse_stopping_hosting_gateway as refuse_stopping_hosting_gateway

# 普通停机从开始解析到确认原实例退出共用的最长时间，单位：秒。
STOP_BUDGET_SECONDS = 15.0


def cmd_gateway_stop(args) -> int:
    return run_gateway_stop(args, sys.modules[__name__])


def _retiring_identity(paths, registration):
    """正常停止回执只能让 CLI 等退出。它永不授予写请求、发信号、清理或宣布退出的权限。"""
    path = getattr(paths, "state", None)
    if not isinstance(path, Path):
        return None
    try:
        raw = read_bytes_beneath(path.parent, (path.name,), max_bytes=GATEWAY_STATE_MAX_BYTES)
        state = load_strict_json(raw) if raw else None
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(state, dict) or state.get("status") != "stopped"
            or state.get("termination_kind") != "planned_stop"
            or type(state.get("exit_code")) is not int or state["exit_code"] != 0):
        return None
    identity = daemon_metadata.complete_process_identity(state.get("process_identity"))
    started, stopped = state.get("started_at"), state.get("stopped_at")
    # PID 登记可能已撤。回执中的 JSON 整数不得越过有符号 pid_t 的可表示范围。
    if (not identity or type(state.get("pid")) is not int or state["pid"] != identity["pid"]
            or state["pid"] > 0x7FFF_FFFF
            or type(started) not in (int, float) or type(stopped) not in (int, float)
            or not 0 < started <= stopped):
        return None
    if registration is not None and (
        registration.get("kind") != "my-agent-gateway"
        or daemon_metadata.complete_process_identity(registration) != identity
        or type(registration.get("started_at")) not in (int, float) or registration["started_at"] != started
    ):
        return None
    return identity


def run_gateway_stop(args, cli, *, handover=None) -> int:
    """轻入口和原宿主内的 restart 使用同一停机实现，依赖由各自入口提供。"""
    if refuse_gateway_command():
        return 2
    entered = getattr(args, "_gateway_stop_started_at", None)
    started_at = entered if type(entered) in (int, float) else cli.time.monotonic()
    if handover is None and any(getattr(args, key, False) is True
                                for key in ("update", "drain", "stop_background", "settled_only")):
        print("显式交接或进程处置需要完整的 Gateway 控制入口，未执行停止。", file=sys.stderr)
        return 2
    checkpoint = getattr(args, "update", False) is True
    stop_background = getattr(args, "stop_background", False) is True
    if checkpoint and any(getattr(args, key, False) is True for key in ("kill", "drain", "stop_background")):
        print("更新交接不能与强停、排空或停止后台进程合用。", file=sys.stderr)
        return 2
    if getattr(args, "settled_only", False) is True and not stop_background:
        print("参数冲突：--settled-only 不能单独使用；如需仅停止已明确终态的遗留后台进程，"
              "请执行：`my-agent gateway stop --stop-background --settled-only`", file=sys.stderr)
        return 2
    args._defer_mcp_connect = True
    agent = cli.make_lightweight_cli_agent_context(args, factory=cli.make_agent)
    paths = cli.gateway_paths(agent)
    if checkpoint:
        pid = cli.get_running_pid(paths.pid, cleanup_stale=False)
        if not pid or cli.refuse_stopping_hosting_gateway(pid):
            print("未确认可交接的 Gateway，未切换版本。", file=sys.stderr)
            return 2
        return handover.checkpoint_stop_for_update(
            agent, paths, pid, started_at=started_at, timeout=getattr(args, "timeout", None),
        )

    # 显式处置仍只作用于停止前登记的原集合。默认连读取这个集合也不做。
    background = cli._background_processes_for_stop(agent) if stop_background else None

    def finish():
        if background is not None:
            return cli._report_background_processes(args, agent, background)
        print("后台进程按原设置保留，本次未盘点。")
        return 0

    # 普通停止冻结首次读到的原代身份，投递时仍由原 PID 写锁内的完整核验裁决。
    try:
        slot_wait = getattr(args, "timeout", None)
        slot_budget = STOP_BUDGET_SECONDS
        if type(slot_wait) in (int, float):
            slot_budget = min(slot_budget, max(0.0, slot_wait))
        registration = daemon_control.read_stop_registration(paths.pid, deadline=started_at + slot_budget)
    except OSError as exc:
        print(f"未确认启动记录（{type(exc).__name__}），未发送停止请求。可稍后重试或取消。", file=sys.stderr)
        return 2
    bound = daemon_metadata.complete_process_identity(registration.payload)
    if registration.load_error or (paths.pid.exists() and (
        not bound or registration.payload.get("kind") != "my-agent-gateway"
    )):
        print("Gateway 进程登记不完整，无法确认是否已退出，已保留原登记。", file=sys.stderr)
        return 2
    try:
        pid = cli.get_running_pid(paths.pid, cleanup_stale=False)
    except (OSError, RuntimeError):
        print("无法核实 Gateway 的主机和进程身份，已保留原登记，未发送停止请求。", file=sys.stderr)
        return 2
    if pid and (not bound or pid != bound["pid"]):
        print("未能锁定原 Gateway 代次，未发送停止请求。", file=sys.stderr)
        return 2
    # 启动中止时先写 stopped 再撤 PID；正常关停也可能先撤 PID、后完成收尾。
    # 两个窗口都不应重投或凭回执报成功。显式交接和资源处置仍走原入口。
    drain = getattr(args, "drain", False) is True
    retiring = None if drain or stop_background else _retiring_identity(paths, registration.payload)
    if retiring and daemon_metadata.process_identity_is_live(retiring) is not True:
        retiring = None
    if not pid and not retiring:
        if bound and daemon_metadata.process_identity_is_live(bound) is not False:
            print("Gateway 进程登记发生变化，无法确认原代退出，未发送停止请求。", file=sys.stderr)
            return 2
        if bound:
            daemon_control.retire_stale_stop_registration(paths.pid, registration)
        print("gateway 未在运行")
        return finish()
    if cli.refuse_stopping_hosting_gateway(retiring["pid"] if retiring else pid):
        return 2
    if drain:
        code = handover.safe_stop_for_update(agent, paths, pid)
        return finish() if code == 0 else code

    # 旧版发行命令 --timeout 3 --kill 仍先给三秒退出窗口，TERM 只消费总预算余额。
    origin = time.monotonic() if stop_background else started_at
    deadline = origin + STOP_BUDGET_SECONDS
    timeout = float(args.timeout if args.timeout is not None else agent.config.gateway_stop_timeout)
    if not math.isfinite(timeout) or timeout < 0:
        print("停止等待时长必须是非负有限秒数，未发送停止请求。", file=sys.stderr)
        return 2
    if retiring:
        remaining = max(0.0, min(deadline, started_at + timeout) - time.monotonic())
        if cli.wait_for_pid_exit(retiring["pid"], remaining):
            print(f"gateway stopped pid={retiring['pid']}")
            return finish()
        print("原服务已在收尾，但尚未确认退出。已保留原回执，可继续等待或稍后重试。", file=sys.stderr)
        return 2
    try:
        stop_payload = cli.write_targeted_gateway_stop_request(
            paths.pid, paths.stop_request, reason=args.reason or "user stop", target_pid=pid,
            source="gateway_cli", expected_identity=bound, deadline=deadline, timeout_seconds=timeout,
        )
    except OSError as exc:
        print(f"未确认停止请求已写入（{type(exc).__name__}），未强制终止。可稍后重试或取消。", file=sys.stderr)
        return 2
    if stop_payload is None:
        print(f"gateway stop target unavailable pid={pid}", file=sys.stderr)
        return 2
    print(render_drain_progress("exiting"), flush=True)
    timeout = min(timeout, max(0.0, deadline - time.monotonic()))
    if cli.wait_for_pid_exit(pid, timeout):
        print(f"gateway stopped pid={pid}")
        return finish()
    if registration.payload.get("status") == "starting":
        # 可能尚未安装信号处理器；只等同代协作退出，不将未证实的退出当成成功。
        print(f"gateway stop requested but still running or exit unconfirmed pid={pid}", file=sys.stderr)
        return 2
    # 既不重置单调时钟的绝对截止，也不把第一段已给出的等待份额再分配一次。
    term_deadline = min(deadline, time.monotonic() + STOP_BUDGET_SECONDS - timeout)
    if cli._force_kill_gateway(cli, paths, pid, stop_payload.get("target_process"), deadline=term_deadline):
        return finish()
    print(f"gateway stop requested but still running or exit unconfirmed pid={pid}", file=sys.stderr)
    return 2


def _force_kill_gateway(cli, paths, pid, identity, *, deadline):
    """沿用 TERM，不刷新预算、不向复用 PID 发信号、不覆盖原代排空证明或新代状态。"""
    identity = daemon_metadata.complete_process_identity(identity)
    if not identity or identity["pid"] != pid:
        return False
    record = daemon_control.read_pid_record_report(paths.pid)
    current = record.payload or {}
    same = (not record.load_error and current.get("kind") == "my-agent-gateway"
            and daemon_metadata.complete_process_identity(current) == identity)
    # 等待中才收到同代回执：不再打断清理，也不把正常停止改记为强停。
    may_signal = (same and _retiring_identity(paths, current) != identity
                  and daemon_control.read_pid_record_report(paths.pid) == record)
    live = daemon_metadata.process_identity_is_live(identity)
    if live is False:
        print(f"gateway stopped pid={pid}")
        return True
    if live is not True or time.monotonic() >= deadline:
        return False
    # 旧代正在收尾时可能已经撤掉 PID 文件。仍等其退出，但不能向无登记或改代的目标发信号。
    if may_signal:
        cli.terminate_pid(pid)
    if not cli.wait_for_pid_exit(pid, min(5.0, max(0.0, deadline - time.monotonic()))):
        return False

    if not may_signal:
        print(f"gateway stopped pid={pid}")
        return True

    from ..agent.gateway_parts.io import gateway_terminal_cleanup_scope, update_json_file_atomic

    def record_exit(current):
        latest = daemon_control.read_pid_record_report(paths.pid)
        if latest.load_error or (latest.payload and daemon_metadata.complete_process_identity(latest.payload) != identity):
            raise _TerminalStateRetained
        if current and (current.get("pid") != pid or current.get("process_identity") != identity
                        or current.get("status") not in {"starting", "running"}):
            raise _TerminalStateRetained
        return {**current, "status": "killed", "pid": pid, "process_identity": identity, "stopped_at": time.time()}

    try:
        with gateway_terminal_cleanup_scope(deadline=deadline):
            update_json_file_atomic(paths.state, record_exit, deadline=deadline)
    except _TerminalStateRetained:
        pass
    except (OSError, ValueError) as exc:
        print(f"原进程已退出，但无法确认状态写入（{type(exc).__name__}）。", file=sys.stderr)
    # 不主动删除 PID 文件。沿原 get_running_pid 的同代 CAS 清理，不误删接班记录。
    print(f"gateway stopped after TERM pid={pid}")
    return True


class _TerminalStateRetained(Exception):
    pass
