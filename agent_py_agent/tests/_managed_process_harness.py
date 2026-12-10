# LLM: 仅开发测试使用；构造隔离目录的真实 host 请求，不连接模型/TUI，不替代实际产品验收。
# 模块用途: 为启动、取消、日志上限与冷查询合同提供同一份测试参数，测试负责回收自己创建的进程。
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.tooling.background_process_launch import BackgroundLaunchRequest
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope


# LLM: 所有地址均归 tmp_path；环境仅传进程，写盘的业务脚本不得包含真实用户配置。
# 函数用途: 建立一条测试 Python 命令，默认具备固定测试身份和足够的日志预算。
def managed_request(
    tmp_path: Path, code: str = "import time; time.sleep(30)", **overrides
) -> BackgroundLaunchRequest:
    tmp_path.mkdir(parents=True, exist_ok=True)
    owner = str(tmp_path)
    values = dict(
        argv=[sys.executable, "-u", "-c", code],
        command="isolated test command",
        cwd=tmp_path,
        log_path=tmp_path / "output.log",
        env=dict(os.environ),
        max_log_bytes=1_000_000,
        store_root=tmp_path / "authority",
        access_scope=ProcessAccessScope("owner-test", "thread-test", owner),
        execution_scope=ProcessExecutionScope(
            owner, "thread-test", "task-test", "run-test", "attempt-test"
        ),
    )
    values.update(overrides)
    return BackgroundLaunchRequest(**values)



# LLM: 屏障只借进程会话 Store 原有的锁（进程内互斥加 flock），不新增产品锁：宿主出生后、发布 running 之前占住锁，
#   拖过 hold_seconds 再放行，确定地复现 CI 高负载下宿主冷启动超过旧的 3 秒启动上限的交错。只拦第一次启动；
#   statuses 记下屏障落下时原记录的状态（须仍是 starting，证明确实挡在宿主发布之前），holders 留给用例收尾 join；
#   给了 release 就在它被置位时提前放行。
# 函数用途: 让下一次托管宿主启动在发布 running 之前被拖过固定时长，返回屏障的观察记录。
def delay_first_host_startup(monkeypatch, hold_seconds=3.5, release=None):
    from agent_py_agent.agent.tooling import background_process_launch

    observe = background_process_launch._observe_startup
    barrier = SimpleNamespace(statuses=[], holders=[])

    def observe_behind_barrier(store, session_id, host_pid, birth, timeout):
        if not barrier.holders:
            held = threading.Event()

            def hold():
                with store.transaction() as transaction:
                    barrier.statuses.append((transaction.load(session_id) or {}).get("status"))
                    held.set()
                    (release or threading.Event()).wait(hold_seconds)

            holder = threading.Thread(target=hold, name="host-startup-barrier", daemon=True)
            barrier.holders.append(holder)
            holder.start()
            held.wait(10)
        return observe(store, session_id, host_pid, birth, timeout)

    monkeypatch.setattr(background_process_launch, "_observe_startup", observe_behind_barrier)
    return barrier
