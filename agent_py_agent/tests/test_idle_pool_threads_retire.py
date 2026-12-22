"""共享线程池里闲下来的线程必须退掉，不按核数常驻。

3.14t 的每个线程各带一张引用计数表、一份跑过函数的字节码副本和自己的堆，闲着也不归还忙时的峰值
（Linux 实测 40 个窗口停下 16 分钟后，175 个线程里的闲置线程仍占 800 多 MiB）。锁定：
- 突发过后，空闲到期的线程全部退役，包括进程级的共享池；
- 小流量只让最近空闲的那个线程接活，其余线程照样到期退役，不会被轮流唤醒而一直留着；
- 监控池同样退役，之后的提交照常执行；进程正常退出时，已接受的监控（在跑的和排队的）都做完才退出，空闲线程不拖延退出。
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time

from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.scheduler.monitor_pool import MonitorPool


# 函数用途: 同时提交 count 个互相等待的作业，在它们都占着线程时核对池真的长到 count 个线程，再一起放行。
def _burst(submit, count, executor):
    barrier, release = threading.Barrier(count + 1), threading.Event()

    def job():
        barrier.wait(10)
        assert release.wait(10)

    futures = [submit(job) for _ in range(count)]
    barrier.wait(10)
    grown = len(executor._threads)
    release.set()
    for future in futures:
        future.result(10)
    assert grown == count


# 函数用途: 等池的线程数降到 limit 以内，返回最后看到的线程数。
def _settle(executor, limit, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(executor._threads) > limit:
        time.sleep(0.01)
    return len(executor._threads)


def test_every_idle_worker_retires_after_a_burst():
    with DurableDaemonThreadPoolExecutor(max_workers=8, idle_timeout_seconds=0.05) as executor:
        _burst(executor.submit, 8, executor)
        assert _settle(executor, 0) == 0
        assert executor.submit(threading.get_ident).result(10)


def test_light_traffic_keeps_one_worker_and_lets_the_others_retire():
    with DurableDaemonThreadPoolExecutor(max_workers=8, idle_timeout_seconds=0.5) as executor:
        _burst(executor.submit, 8, executor)
        # 间隔远小于空闲期限。先进先出地唤醒会让 8 个线程轮流接活，谁也等不到到期。
        until = time.monotonic() + 10.0
        while len(executor._threads) > 1 and time.monotonic() < until:
            executor.submit(lambda: None).result(10)
            time.sleep(0.02)
        assert len(executor._threads) == 1


def test_monitor_pool_threads_retire_after_a_burst(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_executor, "DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS", 0.05)
    pool = MonitorPool(max_workers=6, queue_limit=0)
    names = iter(range(1000))

    def submit(job):
        name = f"monitor-{next(names)}"
        return pool.submit(tmp_path, name, name, job)

    try:
        _burst(submit, 6, pool._executor)
        assert _settle(pool._executor, 0) == 0
        assert submit(lambda: "ran").result(10) == "ran"
    finally:
        pool.shutdown()


_EXIT_PROBE = """
import sys, threading, time
from pathlib import Path
from agent_py_agent.agent.scheduler.monitor_pool import MonitorPool

root = Path(sys.argv[1])
pool = MonitorPool(max_workers=1, queue_limit=1)
started = threading.Event()

def first():
    started.set()
    time.sleep(0.5)
    (root / "running").write_text("done")

pool.submit(root, "running", "run1", first)
pool.submit(root, "queued", "run2", lambda: (root / "queued").write_text("done"))
assert started.wait(10)
idle = MonitorPool(max_workers=2, queue_limit=0)
idle.submit(root, "idle", "run3", lambda: None).result(10)
(root / "leaving").write_text(str(time.time()))
"""


def test_accepted_monitors_finish_before_a_normal_exit(tmp_path):
    subprocess.run([sys.executable, "-c", _EXIT_PROBE, str(tmp_path)], check=True, timeout=60)
    left = time.time() - float((tmp_path / "leaving").read_text())
    assert (tmp_path / "running").read_text() == (tmp_path / "queued").read_text() == "done"
    assert left < daemon_executor.DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS / 2, "空闲工位没有等到自己的空闲期限才放行退出"
