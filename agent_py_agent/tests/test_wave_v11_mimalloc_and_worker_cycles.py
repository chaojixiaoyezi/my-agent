"""Gateway 分配器隔离、临时代理退场和续租工位复用。"""
from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner import worker as runner
from agent_py_agent.agent.common import runtime_manifest
from agent_py_agent.agent.concurrency import lease_scheduler
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import supervisor as gateway_supervisor
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.agent.tooling import shell
from agent_py_agent.cli import gateway_process, supervisor

_MIMALLOC = {"MIMALLOC_ABANDONED_PAGE_PURGE": "1", "MIMALLOC_ABANDONED_RECLAIM_ON_FREE": "1",
             "MIMALLOC_MAX_SEGMENT_RECLAIM": "100", "MIMALLOC_PURGE_DELAY": "0", "MIMALLOC_ARENA_PURGE_MULT": "2"}
_GLIBC = {"MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "131072"}


@pytest.fixture
def huge_page_mode(tmp_path, monkeypatch):
    """写入宿主的透明大页设置；不写就等于没有这个文件的 macOS 或精简内核。"""
    mode = tmp_path / "transparent_hugepage"
    monkeypatch.setattr(runtime_manifest, "_HUGE_PAGE_MODE_FILE", mode)
    return mode


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize(("free_threaded", "gil"), [(1, "0"), (1, "1"), (0, "0")])
def test_allocator_defaults_follow_target_interpreter_and_platform(monkeypatch, huge_page_mode, platform, free_threaded, gil):
    monkeypatch.setattr(runtime_manifest.sysconfig, "get_config_var", lambda name: free_threaded)
    monkeypatch.setattr(runtime_manifest, "sys", SimpleNamespace(platform=platform))
    env = {"PYTHON_GIL": gil}
    assert runtime_manifest.apply_gateway_allocator_defaults(env) is env
    expected = {"PYTHON_GIL": gil, **_GLIBC}
    if free_threaded and gil != "1":
        expected.update(_MIMALLOC)
        if platform == "darwin":
            expected["MIMALLOC_OS_TAG"] = "240"
    assert env == expected
    explicit = dict.fromkeys((*_MIMALLOC, *_GLIBC, "MIMALLOC_OS_TAG"), "17")
    assert runtime_manifest.apply_gateway_allocator_defaults(dict(explicit)) == explicit


@pytest.mark.parametrize("entry", ["supervised_gateway", "cli_gateway", "daemon"])
def test_spawned_process_sees_gateway_defaults_and_shell_drops_them(tmp_path, monkeypatch, huge_page_mode, entry):
    for name in (*_MIMALLOC, *_GLIBC, "MIMALLOC_OS_TAG"):
        monkeypatch.delenv(name, raising=False)
    if runtime_manifest.sysconfig.get_config_var("Py_GIL_DISABLED"):
        monkeypatch.setenv("PYTHON_GIL", "0")
    else:
        monkeypatch.delenv("PYTHON_GIL", raising=False)
    monkeypatch.setenv("MIMALLOC_PURGE_DELAY", "73")
    monkeypatch.setenv("MIMALLOC_VERBOSE", "0")
    paths = SimpleNamespace(root=tmp_path, log=tmp_path / "gateway.log")
    output = tmp_path / "child.json"
    command = [sys.executable, "-c", "import json,os,sys; from pathlib import Path; "
               "Path(sys.argv[1]).write_text(json.dumps({k:os.getenv(k) for k in sys.argv[2:]}))",
               str(output), *_GLIBC, *_MIMALLOC, "MIMALLOC_OS_TAG", "MIMALLOC_VERBOSE"]
    if entry == "supervised_gateway":
        service = SimpleNamespace(_paths=paths, _agent=SimpleNamespace(home_paths=paths), config_path=tmp_path/"config")
        child = gateway_supervisor._spawn_gateway_process(service, command, 0, False)
    elif entry == "cli_gateway":
        child = gateway_process._spawn_gateway_process(paths, command, cwd=tmp_path)
    else:
        child = supervisor._spawn_daemon(command, paths.log)
    with child:
        assert child.wait(10) == 0
    observed = json.loads(output.read_text())
    expected = {**_GLIBC, "MIMALLOC_VERBOSE": "0", **dict.fromkeys(_MIMALLOC), "MIMALLOC_OS_TAG": None,
                "MIMALLOC_PURGE_DELAY": "73"}
    if runtime_manifest.sysconfig.get_config_var("Py_GIL_DISABLED"):
        expected.update(_MIMALLOC, MIMALLOC_PURGE_DELAY="73")
        if sys.platform == "darwin":
            expected["MIMALLOC_OS_TAG"] = "240"
    assert observed == expected
    assert "MALLOC_ARENA_MAX" not in os.environ
    for name, value in expected.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    shell_env = shell._subprocess_text_env()
    assert {*_GLIBC, *_MIMALLOC, "MIMALLOC_OS_TAG", "MallocLargeCache"}.isdisjoint(shell_env)
    assert shell_env["MIMALLOC_VERBOSE"] == os.environ["MIMALLOC_VERBOSE"]


@pytest.mark.parametrize(("setting", "expected"), [
    ("[always] madvise never", {"MIMALLOC_ALLOW_THP": "0"}), ("always [madvise] never", {}), (None, {})])
def test_huge_pages_are_refused_only_where_the_host_forces_them(monkeypatch, huge_page_mode, setting, expected):
    monkeypatch.setattr(runtime_manifest.sysconfig, "get_config_var", lambda name: 1)
    if setting:
        huge_page_mode.write_text(setting + "\n")
    env = runtime_manifest.apply_gateway_allocator_defaults({})
    assert {k: v for k, v in env.items() if "THP" in k} == expected
    assert runtime_manifest.apply_gateway_allocator_defaults({"MIMALLOC_ALLOW_THP": "1"})["MIMALLOC_ALLOW_THP"] == "1"
    monkeypatch.setenv("MIMALLOC_ALLOW_THP", "0")
    assert "MIMALLOC_ALLOW_THP" not in shell._subprocess_text_env()


@pytest.mark.skipif(sys.platform != "linux" or not runtime_manifest.sysconfig.get_config_var("Py_GIL_DISABLED"),
                    reason="透明大页开关只存在于 Linux 的自由线程解释器")
def test_gateway_interpreter_really_runs_without_huge_pages(huge_page_mode):
    # 解释器自带的 mimalloc 若改了选项名，环境变量会被悄悄忽略；这里看内核记下的结果。
    huge_page_mode.write_text("[always] madvise never\n")
    env = runtime_manifest.apply_gateway_allocator_defaults({"PYTHON_GIL": "0"})
    status = subprocess.run([sys.executable, "-c", "print(open('/proc/self/status').read())"],
                            env=env, capture_output=True, text=True, check=True).stdout
    assert "THP_enabled:\t0" in status.splitlines()


def test_renewal_worker_stays_warm_between_owners_and_shutdown_wakes_it(monkeypatch):
    pool = lease_scheduler._FairRenewalExecutor(
        max_workers=2, owner_workers=1, max_queued=8, owner_queue=4, idle_seconds=5)
    entered_wait = threading.Event()
    wait = pool._cv.wait

    def waiting(timeout=None):
        if timeout is not None:
            entered_wait.set()
        return wait(timeout)

    monkeypatch.setattr(pool._cv, "wait", waiting)
    try:
        threads = []
        for owner in ("local/main", "feishu/user/ou_v11") * 3:
            entered_wait.clear()
            threads.append(pool.try_submit(owner, threading.current_thread).result(2))
            assert entered_wait.wait(1)
        assert len(set(threads)) == pool.snapshot()["workers"] == 1
    finally:
        pool.shutdown()
    assert pool.snapshot()["workers"] == 0 and not threads[-1].is_alive()


@pytest.fixture
def no_cycle_collection():
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@pytest.fixture(params=["local", "feishu"])
def owner_config(request, tmp_path):
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    if request.param == "feishu":
        return replace(config, my_agent_owner_provider="feishu", my_agent_owner_kind="user",
                       my_agent_owner_id="ou_v11")
    return config


def _runtime_references(worker):
    # 不只看已清空的外壳；调度快照、历史解析器和技能树也应随独占 worker 一起退场。
    return tuple(weakref.ref(part) for part in (
        worker, worker.scheduler_service, worker.scheduler_repository, worker.skills_service,
    ))


def test_dispose_releases_real_agent_immediately_and_is_idempotent(tmp_path, owner_config, no_cycle_collection):
    worker = SimpleAgent(owner_config, tmp_path)
    references = _runtime_references(worker)
    worker.tools.close_mcp_clients()
    worker.dispose_ephemeral_runtime_references()
    worker.dispose_ephemeral_runtime_references()
    del worker
    assert all(ref() is None for ref in references)


def test_successive_native_workers_release_before_next_slice(tmp_path, owner_config, monkeypatch, no_cycle_collection):
    host = SimpleAgent(owner_config, tmp_path)
    build = runner._build_worker_agent
    references = []

    def observe_build(agent_type, params):
        worker = build(agent_type, params)
        references.append(_runtime_references(worker))
        return worker

    monkeypatch.setattr(runner, "_build_worker_agent", observe_build)
    try:
        for _ in range(4):
            task = host.subagents.create_run(goal="预览工作片")
            params = runner.RunSubagentWorkerParams(owner_config, tmp_path, task.id, "", True, 1, False, "")
            result = runner._run_subagent_worker(params)
            assert result.run_id == task.id and result.dry_run and result.ok
            assert all(ref() is None for ref in references[-1])
        assert len(references) == 4
    finally:
        host.tools.close_mcp_clients()
        host.dispose_ephemeral_runtime_references()


@pytest.mark.parametrize("selection", ["borrowed", "explicit_native"])
def test_external_worker_keeps_its_runtime(tmp_path, monkeypatch, selection):
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    params = runner.RunSubagentWorkerParams(config, tmp_path, "external", "", True, 1, False, "",
                                            worker_agent_type=SimpleAgent if selection == "explicit_native" else None)
    worker = (runner._construct_worker(SimpleAgent, params, config) if selection == "explicit_native"
              else SimpleAgent(config, tmp_path))
    registry = worker.tools
    monkeypatch.setattr(runner, "_build_worker_agent", lambda agent_type, received: worker)
    monkeypatch.setattr(runner, "_run_bound_subagent_worker", lambda agent, received: "finished")
    try:
        assert runner._run_admitted_subagent_worker(params) == "finished"
        assert worker.tools is registry and registry.specs()
    finally:
        worker.dispose_ephemeral_runtime_references()


def test_live_continuation_keeps_worker_until_dispatch_releases_it(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch

    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    params = runner.RunSubagentWorkerParams(config, tmp_path, "continuation", "", False, 1, False, "")
    worker = runner._construct_worker(SimpleAgent, params, config)
    dispatch._remember_background_dispatch(worker, "launch", [params.run_id], "runner")
    ticks = []
    monkeypatch.setattr(runner._HeartbeatTicker, "start", lambda ticker: ticks.append(ticker._operation))
    runner._close_worker_mcp_clients(worker)
    runner._dispose_owned_worker_after_exit(worker, params)
    assert len(ticks) == 1 and not ticks[0]() and worker.tools.specs()
    dispatch._remember_background_result(worker, "launch", {"ok": True})
    assert ticks[0]() and "tools" not in vars(worker)


def test_unconfirmed_bounded_call_finishes_using_worker_before_disposal(tmp_path, monkeypatch):
    from agent_py_agent.agent.backends.bounded_call import (
        BoundedCallExitUnconfirmedError,
        call_with_deadline,
    )

    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    params = runner.RunSubagentWorkerParams(config, tmp_path, "bounded", "", False, 1, False, "")
    ticks, threads, final_use = [], [], []
    release = threading.Event()
    worker = runner._construct_worker(SimpleAgent, params, config)
    monkeypatch.setattr(runner, "_build_worker_agent", lambda agent_type, received: worker)
    monkeypatch.setattr(runner._HeartbeatTicker, "start", lambda ticker: ticks.append(ticker._operation))

    def run(agent, received):
        def borrow():
            threads.append(threading.current_thread())
            assert release.wait(5)
            final_use.append(bool(agent.tools.specs()))

        return call_with_deadline(borrow, resource_key=received.run_id, deadline=time.monotonic() + 0.25,
                                  wait_for_exit=True)

    monkeypatch.setattr(runner, "_run_bound_subagent_worker", run)
    try:
        with pytest.raises(BoundedCallExitUnconfirmedError):
            runner._run_admitted_subagent_worker(params)
        assert len(ticks) == 1 and not ticks[0]()
    finally:
        release.set()
        if threads:
            threads[0].join(5)
    assert final_use == [True] and ticks[0]() and "tools" not in vars(worker)


def test_failed_builder_closes_mcp_and_preserves_original_error(tmp_path, monkeypatch, caplog):
    from agent_py_agent.agent.tooling.registry import ToolRegistry

    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    params = runner.RunSubagentWorkerParams(config, tmp_path, "failed-build", "", True, 1, False, "")
    closed = []
    close, dispose = ToolRegistry.close_mcp_clients, SimpleAgent.dispose_ephemeral_runtime_references

    def fail_build(registry):
        raise ValueError("defer failed")

    def close_clients(registry):
        close(registry)
        closed.append(True)

    def fail_dispose(agent):
        assert closed == [True]
        dispose(agent)
        raise RuntimeError("dispose failed")

    monkeypatch.setattr(ToolRegistry, "defer_declared_mcp_start", fail_build)
    monkeypatch.setattr(ToolRegistry, "close_mcp_clients", close_clients)
    monkeypatch.setattr(SimpleAgent, "dispose_ephemeral_runtime_references", fail_dispose)
    with pytest.raises(ValueError, match="defer failed"):
        runner._construct_worker(SimpleAgent, params, config)
    assert closed == [True] and "WORKER_RUNTIME_DISPOSAL_UNAVAILABLE" in caplog.text


@pytest.mark.parametrize("expires", [False, True])
def test_dispose_waits_for_physical_thread_and_session_closeout(tmp_path, monkeypatch, expires, no_cycle_collection):
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo")
    host = SimpleAgent(config, tmp_path)
    task = host.subagents.create_run(goal="核对晚退出")
    attempt = reserve_runner_start(host.subagents, task.id, launch_id="v11")
    entered, release, settled, disposed = (threading.Event() for _ in range(4))
    original_close, original_settle = runner._close_worker_mcp_clients, runner._after_runner_session
    original_dispose = SimpleAgent.dispose_ephemeral_runtime_references
    business_threads, disposal_facts, references = [], [], []
    released = threading.Event()

    def run(agent, *, params):
        business_threads.append(threading.current_thread())
        references.append(weakref.ref(agent, lambda ref: released.set()))
        if expires:
            entered.set()
            assert release.wait(10)
        return agent.subagents.runner_result.record_runner_result(RecordRunnerResultParams(
            run_id=params.run_id, attempt_id=params.attempt_id, ok=True, dry_run=False, message="done",
            status="DONE", verification_status="VERIFIED"))

    def close(agent):
        if not expires:
            entered.set()
            assert release.wait(10)
        return original_close(agent)

    def settle(agent, params, result, *, attempt_id):
        original_settle(agent, params, result, attempt_id=attempt_id)
        settled.set()

    def dispose(agent):
        disposal_facts.append((business_threads[0].is_alive(), settled.is_set()))
        original_dispose(agent)
        disposed.set()

    monkeypatch.setattr(SimpleAgent, "run_subagent", run)
    monkeypatch.setattr(SimpleAgent, "dispose_ephemeral_runtime_references", dispose)
    monkeypatch.setattr(runner, "_close_worker_mcp_clients", close)
    monkeypatch.setattr(runner, "_after_runner_session", settle)
    try:
        params = runner.RunSubagentWorkerParams(config, tmp_path, task.id, "", False, 1, False, "",
                                                timeout_seconds=0.25 if expires else 5, expected_attempt_id=attempt)
        result = runner._run_subagent_worker(params)
        assert entered.is_set() and result.status == ("TIMEOUT" if expires else "DONE")
        assert business_threads[0].is_alive() and not disposed.is_set()
        release.set()
        assert disposed.wait(10)
        assert disposal_facts == [(False, True)]
        assert released.wait(10) and references[0]() is None
    finally:
        release.set()
        host.tools.close_mcp_clients()
        original_dispose(host)
