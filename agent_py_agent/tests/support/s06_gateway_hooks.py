"""S0-6 回归样例的 Gateway 子进程启动引导（只供测试）。

在真实入口之前：
- 按 MY_AGENT_S06_FILLER_FDS 抬高软限并占住低编号 FD，使之后接受的 socket 编号 ≥1024（样例④）；
- 按 MY_AGENT_S06_CONTROL_DIR 启动一个后台线程：测试在 hold 文件里写入隔离宿主下的 glob，钩子把匹配库的
  普通车道额度预约到满（只预约容量，不开物理连接），写 held。占满期间其它调用方照常收到真实拒绝；普通车道先有界
  等待再拒绝（S3-4），同库有进展时等得更久，所以要等第一次拒绝真正从等待里抛给“工具前账本求值”之后，才归还全部
  额度（一次性），让回退结果能落库并回送模型；测试写 release 也会归还。归还后写
  refused.json（占满期间每次拒绝的原因与调用栈尾）和 released（样例③）。
- 按 MY_AGENT_S06_CAPACITY_PROBE 安装修正后的 B5 容量拒绝探针（capacity_refusal_probe），结果写到该路径。
然后照原样运行 `python -m agent_py_agent`。
"""
from __future__ import annotations

import json
import os
import runpy
import threading
import time
import traceback
from pathlib import Path

# 控制目录轮询间隔（秒）。
_POLL_SECONDS = 0.05
# 工具前账本求值所在的生产函数名（tool_call_runtime 调 write_boundary_with_runtime_ledger）。
_PRE_TOOL_LEDGER_FRAME = "write_boundary_with_runtime_ledger"
# 拒绝抛出等待之后再多占的余量（秒），保证调用方已经拿到它再归还。
_RELEASE_MARGIN_SECONDS = 0.3


def _fill_fds(target: int) -> list[int]:
    import resource

    if target <= 0:
        return []
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = target + 4096
    if soft < wanted and (hard == resource.RLIM_INFINITY or hard >= wanted):
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    fillers = []
    root = "/dev/fd" if os.path.isdir("/dev/fd") else "/proc/self/fd"
    while len(os.listdir(root)) < target:
        fillers.append(os.open(os.devnull, os.O_RDONLY))
    return fillers


def _hold_local_databases(control: Path) -> None:
    from agent_py_agent.agent.common.json_io import write_json_file_atomic
    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    home = Path(os.environ["MY_AGENT_HOME"])
    ledger = sqlite_pool._CAPACITY
    original, waiting = ledger.reserve, sqlite_pool.reserve_sqlite_connection_waiting
    lock = threading.Lock()
    state = {"armed": False, "held": set(), "tickets": [], "refused": [], "releasing": False, "released": False}

    def release(reason):
        with lock:
            if state["released"]:
                return
            state["released"] = True
            tickets, state["tickets"], state["armed"] = state["tickets"], [], False
            refused = list(state["refused"])
        for ticket in tickets:
            ticket.release()
        (control / "refused.json").write_text(json.dumps(refused))
        (control / "released").write_text(reason)

    def reserve(ticket, db_limit, process_limit, source_limit):
        refusal = original(ticket, db_limit, process_limit, source_limit)
        if refusal and state["armed"] and str(ticket.database) in state["held"]:
            frames = [frame.name for frame in traceback.extract_stack()[:-1]]
            pre_tool = _PRE_TOOL_LEDGER_FRAME in frames
            with lock:
                state["refused"].append({"reason": refusal, "pre_tool_ledger": pre_tool, "frames": frames[-12:]})
        return refusal

    def reserve_waiting(path, **options):
        try:
            return waiting(path, **options)
        except RuntimeDatabaseDeferred:
            if state["armed"] and str(sqlite_pool._absolute(path)) in state["held"] and any(
                    frame.name == _PRE_TOOL_LEDGER_FRAME for frame in traceback.extract_stack()):
                with lock:
                    schedule, state["releasing"] = not state["releasing"], True
                if schedule:
                    timer = threading.Timer(_RELEASE_MARGIN_SECONDS, release, ("pre_tool_ledger",))
                    timer.daemon = True
                    timer.start()
            raise

    ledger.reserve = reserve
    sqlite_pool.reserve_sqlite_connection_waiting = reserve_waiting
    while True:
        time.sleep(_POLL_SECONDS)
        if not state["tickets"] and (control / "hold").exists() and not (control / "held").exists():
            # 先回收已停放的本地库热连接（13c9ee80f 托管请求复用热连接），再占满额度以复现冷借用容量拒绝。
            sqlite_pool.retire_idle_connections(now=float("inf"))
            held = {}
            for path in sorted(home.glob((control / "hold").read_text().strip())):
                count = 0
                while True:
                    try:
                        state["tickets"].append(sqlite_pool.reserve_sqlite_connection(path))
                    except RuntimeDatabaseDeferred:
                        break
                    count += 1
                held[str(path.relative_to(home))] = count
                state["held"].add(str(sqlite_pool._absolute(path)))
            state["armed"] = True
            write_json_file_atomic(control / "held", held)
        if (control / "release").exists() and not (control / "released").exists():
            release("test")


def _allow_test_to_pause_stop_maintenance(control: Path) -> None:
    from agent_py_agent.agent.gateway_parts import control_operation_service

    advance = control_operation_service._advance_stop_obligation

    def advance_unless_paused(agent, paths, operation_id):
        # 只暂停指定操作的后台推进，HTTP GET 和同 ID POST 仍走原路由。
        if (control / f"pause-stop-maintenance-{operation_id}").exists():
            return False
        return advance(agent, paths, operation_id)

    control_operation_service._advance_stop_obligation = advance_unless_paused


# 函数用途: 安装样例钩子后运行真实 Gateway 入口。
def main() -> None:
    fillers = _fill_fds(int(os.environ.get("MY_AGENT_S06_FILLER_FDS") or 0))
    if os.environ.get("MY_AGENT_S06_CAPACITY_PROBE"):
        from agent_py_agent.tests.support.capacity_refusal_probe import CapacityRefusalProbe

        CapacityRefusalProbe(os.environ["MY_AGENT_S06_CAPACITY_PROBE"])
    control = os.environ.get("MY_AGENT_S06_CONTROL_DIR")
    if control:
        _allow_test_to_pause_stop_maintenance(Path(control))
        threading.Thread(target=_hold_local_databases, args=(Path(control),), name="s06-local-db-holder",
                         daemon=True).start()
    try:
        runpy.run_module("agent_py_agent", run_name="__main__", alter_sys=True)
    finally:
        for fd in fillers:
            try:
                os.close(fd)
            except OSError:
                pass
