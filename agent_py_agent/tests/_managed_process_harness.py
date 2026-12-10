# LLM: 仅开发测试使用；构造隔离目录的真实 host 请求，不连接模型/TUI，不替代实际产品验收。
# 模块用途: 为启动、取消、日志上限与冷查询合同提供同一份测试参数，测试负责回收自己创建的进程。
from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager
from contextvars import copy_context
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


# LLM: 屏障直接接管第一次启动中派生宿主的 Store 事务，由屏障线程持同一原锁（线程锁+flock）完成派生后继续按住
#   hold_seconds 再释放，消除派生事务放锁与 _observe_startup 重抢锁之间的竞态窗口；不新增产品锁。
#   statuses 记下锁未释放时原记录的状态（必然仍是 starting），holders 留给用例收尾 join；给了 release 可提前放行。
# 函数用途: 让下一次托管宿主启动在派生后无缝按住原 Store 锁固定时长，返回确定性的屏障观察记录。
def delay_first_host_startup(monkeypatch, hold_seconds=3.5, release=None):
    from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore

    orig_transaction = ProcessSessionStore.transaction
    barrier = SimpleNamespace(statuses=[], holders=[])
    gate_lock = threading.Lock()

    @contextmanager
    def transaction_with_barrier(self, *args, **kwargs):
        launches = self.root / ".launches"
        spec_files = sorted(launches.glob("*.json")) if launches.is_dir() else []
        claim = False
        if spec_files:
            with gate_lock:
                if not barrier.holders:
                    claim = True
                    session_id = spec_files[0].stem
                    entered = threading.Event()
                    body_done = threading.Event()
                    recorded = threading.Event()
                    box: dict[str, object] = {}

                    def hold():
                        try:
                            with orig_transaction(self, *args, **kwargs) as tx:
                                box["tx"] = tx
                                entered.set()
                                body_done.wait()
                                if not box.get("failed"):
                                    barrier.statuses.append((tx.load(session_id) or {}).get("status"))
                                    recorded.set()
                                    (release or threading.Event()).wait(hold_seconds)
                                else:
                                    recorded.set()
                        except BaseException as exc:
                            box["exc"] = exc
                            entered.set()
                            recorded.set()

                    ctx = copy_context()
                    holder = threading.Thread(
                        target=ctx.run, args=(hold,), name="host-startup-barrier", daemon=True
                    )
                    barrier.holders.append(holder)
                    holder.start()
        if not claim:
            with orig_transaction(self, *args, **kwargs) as tx:
                yield tx
            return
        entered.wait(10)
        if "exc" in box:
            raise box["exc"]
        try:
            yield box["tx"]
        except BaseException:
            box["failed"] = True
            raise
        finally:
            body_done.set()
            recorded.wait(10)

    monkeypatch.setattr(ProcessSessionStore, "transaction", transaction_with_barrier)
    return barrier
