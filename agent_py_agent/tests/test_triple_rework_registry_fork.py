"""三方审计 H14 回归：fork 时其它线程持有的 ProcessRegistry 锁不能让子进程第一次使用 registry 就永久卡住。

daemonize 等 fork 不 exec 的路径里，子进程只剩执行 fork 的线程；父进程其它线程持有的 registry 互斥或根锁在子进程里
永远没人释放。现在 os.register_at_fork(after_in_child=...) 在子进程取用任何继承锁之前，为每个存活 registry（WeakSet，
不延长无人使用的实例）重建互斥、根锁表、回收标记，并丢掉父进程的 Popen 句柄缓存。

真实 fork 只在独立的单线程解释器里做（与 test_sqlite_scope_lifetime 同一做法），不在 pytest 进程里 fork。
子进程的 registry 操作在工作线程里跑、主线程有界等待后 os._exit；父侧只 waitpid 自己的子 PID，到期 SIGKILL 该 PID。
"""

from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import textwrap
import threading
import weakref
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import process_registry as registry_module
from agent_py_agent.agent.tooling.process_registry import ProcessRegistry

pytestmark = pytest.mark.skipif(os.name != "posix" or not hasattr(os, "fork"), reason="POSIX fork semantics")

# 子进程里 registry 操作的有界等待（秒）：旧实现在这里等到期，以退出码 42 报告“卡在继承锁”。
_CHILD_WORK_SECONDS = 5.0

_FORK_SCRIPT = textwrap.dedent("""
    import json, os, signal, subprocess, sys, threading, time, warnings
    from pathlib import Path
    from types import SimpleNamespace
    from agent_py_agent.agent.tooling import process_registry as registry_module
    from agent_py_agent.agent.tooling.process_registry import ProcessRegistry

    registry_module.SUBPROCESS_LATE_EXIT_POLL_SECONDS = 0.01
    mode, store_root, child_seconds = sys.argv[1], Path(sys.argv[2]), float(sys.argv[3])
    registry = ProcessRegistry()
    parent_child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    report = {"mode": mode}
    try:
        with registry._lock:  # 与生产同一纪律：_processes 只在 registry 锁内改，回收线程在锁内复制
            registry._processes[("cache-root", "bg-parent")] = SimpleNamespace(process=parent_child)
        registry.retain_child_reap(parent_child)
        lock_before = registry._lock
        held, release = threading.Event(), threading.Event()

        def hold():
            if mode == "module_locks":
                # 模块级缓存锁 + 一条领头线程仍在途的出生身份采集（跟随者无超时等待）。
                with registry_module._LEGACY_BIRTH_CACHE_LOCK, registry_module._PS_RELATION_CACHE_LOCK:
                    registry_module._PID_BIRTH_TOKEN_FLIGHTS[(os.getpid(), "in-flight")] = threading.Event()
                    held.set()
                    release.wait(60)
                return
            lock = registry._lock if mode == "registry_lock" else registry._root_lock(str(store_root))
            with lock:
                held.set()
                release.wait(60)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        assert held.wait(10), "holder never acquired the lock"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            code = 45
            try:
                done, outcome = threading.Event(), {}

                def work():
                    try:
                        own = subprocess.Popen([sys.executable, "-c", "pass"])
                        registry.retain_child_reap(own)  # 登记自己的工作，按需拉起本进程的回收线程
                        outcome["missing"] = registry.get("bg-missing", store_root=store_root)  # 根锁 + 磁盘权威
                        with registry_module._LEGACY_BIRTH_CACHE_LOCK, registry_module._PS_RELATION_CACHE_LOCK:
                            outcome["flights"] = dict(registry_module._PID_BIRTH_TOKEN_FLIGHTS)
                        deadline = time.monotonic() + child_seconds
                        while own.returncode is None and time.monotonic() < deadline:
                            time.sleep(0.01)
                        outcome["own_reaped"] = own.returncode == 0
                        outcome["parent_handle_untouched"] = parent_child.returncode is None
                        outcome["parent_handle_dropped"] = (
                            all(proc is not parent_child for proc in registry._pending_reap)
                            and registry._processes[("cache-root", "bg-parent")].process is None)
                    except BaseException as error:
                        outcome["error"] = repr(error)
                    finally:
                        done.set()

                threading.Thread(target=work, daemon=True).start()
                if not done.wait(child_seconds):
                    code = 42  # 卡在继承的锁上
                elif "error" in outcome:
                    print("child error:", outcome["error"], file=sys.stderr, flush=True)
                    code = 44
                elif outcome != {"missing": None, "flights": {}, "own_reaped": True,
                                 "parent_handle_untouched": True, "parent_handle_dropped": True}:
                    print("child outcome:", outcome, file=sys.stderr, flush=True)
                    code = 43
                else:
                    code = 0
            finally:
                os._exit(code)
        deadline, status = time.monotonic() + child_seconds * 3, None
        while time.monotonic() < deadline:
            waited, raw = os.waitpid(pid, os.WNOHANG)
            if waited == pid:
                status = raw
                break
            time.sleep(0.01)
        if status is None:
            os.kill(pid, signal.SIGKILL)  # 只处理自己 fork 出的子 PID
            os.waitpid(pid, 0)
            report["child"] = "killed"
        else:
            report["child"] = os.waitstatus_to_exitcode(status)
        release.set()
        holder.join(10)
        report["parent_lock_kept"] = registry._lock is lock_before
        parent_child.stdin.close()
        deadline = time.monotonic() + 10
        while parent_child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        report["parent_reaped"] = parent_child.returncode == 0
    finally:
        if parent_child.poll() is None:
            parent_child.kill()
            parent_child.wait(5)
    print(json.dumps(report))
""")


@pytest.mark.parametrize("mode", ["registry_lock", "root_lock", "module_locks"])
def test_child_forked_while_another_thread_holds_registry_lock_can_use_registry(tmp_path, mode):
    store_root = tmp_path / "sessions"
    store_root.mkdir()
    result = subprocess.run([sys.executable, "-c", _FORK_SCRIPT, mode, str(store_root), str(_CHILD_WORK_SECONDS)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {"mode": mode, "child": 0, "parent_lock_kept": True, "parent_reaped": True}, result.stderr


def test_reset_rebuilds_private_locks_and_drops_handles_without_forking():
    registry = ProcessRegistry()
    handle = SimpleNamespace(pid=-1)
    registry._processes[("root", "bg-1")] = SimpleNamespace(process=handle)
    registry._pending_reap.append(handle)
    registry._reaper_pid = os.getpid()
    old_lock, old_root = registry._lock, registry._root_lock("root")
    held, release = threading.Event(), threading.Event()

    def hold():
        with old_lock, old_root:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(10)
        registry._reset_after_fork_in_child()  # 等价于子进程回调对这个实例做的事
        assert registry._lock is not old_lock and registry._lock.acquire(timeout=1)
        registry._lock.release()
        new_root = registry._root_lock("root")
        assert new_root is not old_root and new_root.acquire(timeout=1)
        new_root.release()
        assert registry._pending_reap == [] and registry._reaper_pid == 0
        assert registry._processes[("root", "bg-1")].process is None
    finally:
        release.set()
        holder.join(10)


def test_fork_hook_tracks_registries_without_keeping_them_alive():
    registry = ProcessRegistry()
    assert registry in registry_module._LIVE_REGISTRIES
    assert registry_module.process_registry in registry_module._LIVE_REGISTRIES
    probe = weakref.ref(registry)
    del registry
    gc.collect()
    assert probe() is None
