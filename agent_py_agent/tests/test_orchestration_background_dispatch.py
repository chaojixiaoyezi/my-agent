"""Focused tests for background subagent dispatch helpers."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.params import DispatchParams
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.tests.support.ci_release_layout import (
    assert_business_module,
    assert_business_origins,
    child_origin_capture,
)


def test_background_dispatch_project_root_is_repo_root():
    """后台 cwd 必须可运行同源 CLI；开发 sentinel 只适用于源码树，包内业务仍严格来自当前 runtime。"""
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch

    root = background_dispatch._project_root()
    origin = assert_business_module(background_dispatch)

    assert root.is_dir()
    assert (root / "agent_py_agent").is_dir()
    assert (root / "agent_py_agent/config/agent_config.yaml").is_file()
    if origin.suffix == ".py":
        assert (root / "pyproject.toml").is_file()
    # 源码子进程明确加入已校验的 checkout；发行 -I 不加业务源码，沿同一个 sys.prefix 导入。
    prefix = f"import sys; sys.path.insert(0, {str(root)!r})\n" if origin.suffix == ".py" else ""
    code = prefix + "import agent_py_agent.agent.agent_core.orchestration.background.dispatch\n"
    code += "import agent_py_agent.cli\n" + child_origin_capture("print(json.dumps(facts))")
    child = subprocess.run([sys.executable, "-I", "-c", code], cwd=root,
                           capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stdout + child.stderr
    facts = json.loads(child.stdout)
    origins = assert_business_origins(facts, cwd=root)
    assert origins[background_dispatch.__name__] == origin


def test_new_background_launch_does_not_inherit_previous_pid(tmp_path):
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="旧进程号隔离")
    manager.mutate(task.id, lambda current: current.attributes.update(background_start={"launch_id": "old-launch", "status": "reclaimed", "pid": 111}))
    expected = reserve_runner_start(manager, task.id)
    request = background_dispatch._BackgroundDispatchRequest(
        SimpleNamespace(subagents=manager), [task.id], "new-launch", object(), object(),
        DispatchParams(expected_attempt_ids={task.id: expected}),
    )
    assert background_dispatch.mark_background_start(request, status="launching") == []
    record = manager.load(task.id).attributes["background_start"]
    assert record["launch_id"] == "new-launch"
    assert "pid" not in record
    assert background_dispatch.mark_background_start(request, status="running", pid=333) == []
    assert manager.load(task.id).attributes["background_start"]["pid"] == 333


def test_background_result_without_explicit_ok_is_failed():
    """后台 dispatch 结果必须明确 ok=True 才能标 finished。"""
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch

    agent = SimpleNamespace(
        _background_subagent_dispatches={
            "launch-1": {"run_ids": ["child-1"], "thread_name": "thread-1", "status": "running"}
        }
    )

    background_dispatch._remember_background_result(agent, "launch-1", {"summary": "missing ok"})

    assert agent._background_subagent_dispatches["launch-1"]["status"] == "failed"


def test_background_dispatch_worker_uses_captured_backend_override(tmp_path):
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch
    captured_backend = object()
    seen = {}
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="显式后端注入")
    expected = reserve_runner_start(manager, task.id)
    class Agent:
        subagents = manager
        def dispatch_subagents(self, *_args, **_kwargs):
            seen["backend_override"] = getattr(self, "_subagent_worker_backend_override", None)
            return SimpleNamespace(summary="ok", records=[])
    agent = Agent()
    request = background_dispatch._BackgroundDispatchRequest(
        agent, [task.id], "launch-1", object(), object(),
        DispatchParams(expected_attempt_ids={task.id: expected}), captured_backend,
    )
    assert background_dispatch.mark_background_start(request, status="launching") == []
    background_dispatch._background_dispatch_worker(request)
    assert seen["backend_override"] is captured_backend
    assert manager.load(task.id).attributes["background_start"]["status"] == "finished"
    assert not hasattr(agent, "_subagent_worker_backend_override")


def test_background_dispatch_does_not_capture_shared_provider():
    """Gateway 恢复线程的未配置 backend、父级 A 都不能覆盖 child 的 B。"""
    from agent_py_agent.agent.agent_core.orchestration.background.dispatch import (
        _captured_backend_override,
    )
    from agent_py_agent.agent.backends.base import UnconfiguredBackend

    agent = SimpleNamespace(config=SimpleNamespace(my_agent_owner_provider="local", my_agent_owner_kind="user",
                                                 my_agent_owner_id="alice"), backend=UnconfiguredBackend())
    assert _captured_backend_override(agent) is None
    agent.backend = SimpleNamespace(name="parent-A")
    assert _captured_backend_override(agent) is None
    explicit = agent._subagent_worker_backend_override = object()
    assert _captured_backend_override(agent) is explicit


def test_concurrent_dispatch_injections_are_thread_local(monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.core import SimpleAgent

    barrier = threading.Barrier(2)
    seen = []

    class Agent:
        _subagent_worker_backend_override = SimpleAgent._subagent_worker_backend_override

        def dispatch_subagents(self, router, *_args, **_kwargs):
            barrier.wait(timeout=5)
            seen.append((router, self._subagent_worker_backend_override))
            barrier.wait(timeout=5)
            return SimpleNamespace(summary="ok", records=[])

    agent = Agent()
    monkeypatch.setattr(dispatch, "mark_background_start", lambda *_a, **_k: [])
    monkeypatch.setattr(dispatch, "_remember_background_result", lambda *_a, **_k: None)

    def check(backend):
        request = dispatch._BackgroundDispatchRequest(agent, [], str(id(backend)), backend, None, None, backend)
        previous = agent._subagent_worker_backend_override = object()
        dispatch._background_dispatch_worker(request)
        assert agent._subagent_worker_backend_override is previous
        del agent._subagent_worker_backend_override
        assert not hasattr(agent, "_subagent_worker_backend_override")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(check, [object(), object()]))
    assert len(seen) == 2 and all(expected is actual for expected, actual in seen)
    assert not hasattr(agent, "_subagent_worker_backend_override")


def test_parallel_tool_context_preserves_only_explicit_dispatch_injection():
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
        _capture_parallel_thread_context,
        _install_parallel_thread_context,
        _restore_parallel_thread_context,
    )
    from agent_py_agent.agent.core import SimpleAgent

    class Agent:
        _subagent_worker_backend_override = SimpleAgent._subagent_worker_backend_override

    agent = Agent()
    injected = agent._subagent_worker_backend_override = object()
    context = _capture_parallel_thread_context(agent)

    def run():
        assert not hasattr(agent, "_subagent_worker_backend_override")
        previous = _install_parallel_thread_context(agent, context)
        try:
            assert agent._subagent_worker_backend_override is injected
        finally:
            _restore_parallel_thread_context(agent, previous)
        assert not hasattr(agent, "_subagent_worker_backend_override")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(run).result(timeout=5)
    assert agent._subagent_worker_backend_override is injected


@pytest.mark.parametrize("base_model", ["", "parent-A"])
def test_worker_recovers_child_model_without_dispatch_backend(tmp_path, monkeypatch, base_model):
    """续派必须恢复 child thread 的模型，包括 Gateway 无默认、父子异模型和 child 后续换模型。"""
    from dataclasses import replace

    from agent_py_agent.agent.agent_core.orchestration.background.dispatch import (
        _captured_backend_override,
    )
    from agent_py_agent.agent.agent_core.runner.worker import (
        RunSubagentWorkerParams,
        _build_worker_agent,
    )
    from agent_py_agent.agent.conversation.models import ConversationThread
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.tests.test_model_profiles import Host, add

    class Worker(Host):
        def __init__(self, config, root):
            super().__init__(root / "config")
            self.config = config
            self.backend = SimpleNamespace(name=config.model_name)
            self.subagents = SimpleNamespace(owner_id="alice", workspace_root=root)
            self.conversation_store = ConversationStore(root / "conversations")

    base = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="openai_compatible", model_name=base_model, my_agent_owner_provider="local",
                       my_agent_owner_kind="user", my_agent_owner_id="alice")
    host = Worker(base, tmp_path)
    a, _ = add(host, model_name="child-A")
    b, _ = add(host, model_name="child-B")
    task = SimpleNamespace(attributes={"host_model_profile.v1": {"profile_id": a}}, agent_thread_id="child-thread")
    monkeypatch.setattr("agent_py_agent.agent.agent_core.runner.worker.authorize_operation", lambda *_a: task)
    params = RunSubagentWorkerParams(base, tmp_path, "child-run", "", False, 4, False, "",
                                   backend_override=_captured_backend_override(host))
    worker = _build_worker_agent(Worker, params)
    assert worker.config.model_name == worker.backend.name == "child-A"
    host.conversation_store.threads.write(ConversationThread("child-thread", "alice", owner_id="alice", model_profile_id=b))
    execute_model_profile_operation(host, "set_default", {"profile_id": "default"})
    recovered = _build_worker_agent(Worker, replace(params, backend_override=_captured_backend_override(host)))
    assert recovered.config.model_name == recovered.backend.name == "child-B"


def test_start_background_dispatch_reports_mark_errors(tmp_path, monkeypatch):
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="启动写入失败")
    agent = SimpleNamespace(config=SimpleNamespace(model_backend="minimax"), subagents=manager)
    monkeypatch.setattr(background_dispatch, "_auto_start_dispatch_args", lambda *_a, **_k: (object(), object(), DispatchParams()))
    monkeypatch.setattr(manager, "mutate", lambda *_: (_ for _ in ()).throw(ValueError("state broken")))
    monkeypatch.setattr(background_dispatch, "_spawn_background_dispatch_process", lambda *_: pytest.fail("接纳写失败不得启动"))
    result = background_dispatch._start_background_dispatch(agent, [task.id])
    assert result["status"] == "failed"
    assert result["background_mark_errors"][0]["run_id"] == task.id
    assert result["background_mark_errors"][0]["category"] == "data_parse"


@pytest.mark.parametrize("managed", [False, True])
def test_background_start_publication_releases_same_root_creation_guard(tmp_path, monkeypatch, managed):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.common.queued_launch_registry import queued_launch_held
    from agent_py_agent.agent.subagents import runner_start
    from agent_py_agent.agent.subagents.coordination import holds_any_creation_guard
    from agent_py_agent.agent.subagents.process_control import BACKGROUND_START_STALE_SECONDS
    from agent_py_agent.agent.subagents.services.persistence import projections

    root = "background-start-root"
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner") if managed else "")
    first = manager.create_run(goal="首批后台启动", root_id=root)
    sibling = manager.create_run(goal="首批第二项", root_id=root)
    other = manager.create_run(goal="同根另一批后台启动", root_id=root)
    agent = SimpleNamespace(config=SimpleNamespace(model_backend="echo"), subagents=manager)
    monkeypatch.setattr(dispatch, "_auto_start_dispatch_args", lambda *_a, **_k: (object(), object(), DispatchParams()))
    entered, release = threading.Event(), threading.Event()
    held_at_publication = []
    handed_off = []
    real_sync = projections.sync_derived_projections
    real_stale = runner_start.background_start_record_stale

    def sync(manager, task, *args, **kwargs):
        if task.id == first.id and task.attributes.get("background_start", {}).get("status") == "launching":
            held_at_publication.append(holds_any_creation_guard())
            if not entered.is_set():
                entered.set()
                assert release.wait(10)
        return real_sync(manager, task, *args, **kwargs)

    def stale(task, record):
        if task.id == first.id:
            record = {**record, "updated_at": time.time() - BACKGROUND_START_STALE_SECONDS - 1}
        return real_stale(task, record)

    def hand_off(_agent, request, _mark_errors):
        assert not holds_any_creation_guard()
        assert queued_launch_held(request.launch_id)
        handed_off.append(dict(request.params.expected_attempt_ids))
        return {"status": "started", "run_ids": request.run_ids}

    monkeypatch.setattr(projections, "sync_derived_projections", sync)
    monkeypatch.setattr(runner_start, "background_start_record_stale", stale)
    monkeypatch.setattr(dispatch, "_start_inprocess_dispatch", hand_off)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_start = executor.submit(dispatch._start_background_dispatch, agent, [first.id, sibling.id], root_id=root)
        try:
            assert entered.wait(5)
            assert held_at_publication == [False]
            records = {task.id: manager.load(task.id).attributes["background_start"] for task in (first, sibling)}
            assert all(record["status"] == "launching" for record in records.values())
            duplicate_and_other = executor.submit(
                dispatch._start_background_dispatch, agent, [first.id, other.id], root_id=root,
            ).result(timeout=5)
            assert duplicate_and_other["reused_run_ids"] == [first.id]
            assert manager.load(first.id).attributes["background_start"] == records[first.id]
            other_record = manager.load(other.id).attributes["background_start"]
            assert other_record["status"] == "launching"
            assert other_record["attempt_id"] != records[first.id]["attempt_id"]
            assert handed_off == [{other.id: other_record["attempt_id"]}]
        finally:
            release.set()
        assert first_start.result(timeout=5)["status"] == "started"
    assert handed_off[1:] == [{run_id: record["attempt_id"] for run_id, record in records.items()}]
    assert not queued_launch_held(records[first.id]["launch_id"])
    assert not queued_launch_held(other_record["launch_id"])


def test_background_start_projection_failure_keeps_original_worker_handoff(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.common.queued_launch_registry import queued_launch_held
    from agent_py_agent.agent.subagents.services.persistence import projections

    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="派生发表失败后的后台启动")
    agent = SimpleNamespace(config=SimpleNamespace(model_backend="echo"), subagents=manager)
    monkeypatch.setattr(dispatch, "_auto_start_dispatch_args", lambda *_a, **_k: (object(), object(), DispatchParams()))
    real_sync = projections.sync_derived_projections
    calling_thread = threading.current_thread()
    failures = []
    handed_off = []

    def sync(manager, current, *args, **kwargs):
        record = current.attributes.get("background_start", {})
        if threading.current_thread() is calling_thread and current.id == task.id and record.get("status") == "launching":
            failures.append(record["attempt_id"])
            raise OSError("后台启动派生发表不可用")
        return real_sync(manager, current, *args, **kwargs)

    def hand_off(_agent, request, _mark_errors):
        assert queued_launch_held(request.launch_id)
        handed_off.append(request.params.expected_attempt_ids[task.id])
        return {"status": "started", "run_ids": request.run_ids}

    monkeypatch.setattr(projections, "sync_derived_projections", sync)
    monkeypatch.setattr(dispatch, "_start_inprocess_dispatch", hand_off)
    result = dispatch._start_background_dispatch(agent, [task.id])
    record = manager.load(task.id).attributes["background_start"]
    repeated = dispatch._start_background_dispatch(
        agent, [task.id], expected_attempt_ids={task.id: record["attempt_id"]},
    )
    assert result["status"] == "started"
    assert repeated["reused_run_ids"] == [task.id]
    assert failures == handed_off == [record["attempt_id"]]
    assert not queued_launch_held(record["launch_id"])


def test_start_background_dispatch_marks_channel_failure_on_immediate_process_exit(tmp_path, monkeypatch):
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch
    from agent_py_agent.agent.common.queued_launch_registry import queued_launch_held

    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="立即退出")
    agent = SimpleNamespace(config=SimpleNamespace(model_backend="minimax"), subagents=manager)
    monkeypatch.setattr(background_dispatch, "_auto_start_dispatch_args", lambda *_a, **_k: (object(), object(), DispatchParams()))

    def spawn(_agent, request, **_options):
        assert queued_launch_held(request.launch_id)
        return SimpleNamespace(pid=12345, poll=lambda: 2)

    monkeypatch.setattr(background_dispatch, "_spawn_background_dispatch_process", spawn)
    result = background_dispatch._start_background_dispatch(agent, [task.id])
    assert result["status"] == "failed"
    assert result["failure_type"] == "background_dispatch_startup"
    current = manager.load(task.id)
    assert current.status == "CHANNEL_ERROR"
    assert current.channel_status == "BROKEN"
    assert current.failure_type == "background_dispatch_startup"
    assert not queued_launch_held(current.attributes["background_start"]["launch_id"])


def test_start_background_dispatch_persists_pid_before_startup_poll(tmp_path, monkeypatch):
    """父进程先落 PID，再让子进程继续启动，避免双方争抢同一任务锁。"""
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch

    events: list[str] = []
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="先记录进程号")
    agent = SimpleNamespace(
        config=SimpleNamespace(model_backend="minimax"),
        subagents=manager,
    )
    monkeypatch.setattr(
        background_dispatch,
        "_auto_start_dispatch_args",
        lambda _agent, _run_ids, background_launch_id="": (object(), object(), DispatchParams()),
    )
    monkeypatch.setattr(
        background_dispatch,
        "mark_background_start",
        lambda _request, *, status, **_kwargs: events.append(status) or [],
    )
    monkeypatch.setattr(
        background_dispatch,
        "_spawn_background_dispatch_process",
        lambda _agent, _request, **_options: SimpleNamespace(
            pid=12345,
            poll=lambda: events.append("poll") or None,
        ),
    )
    monkeypatch.setattr(
        background_dispatch,
        "_background_process_started_payload",
        lambda _agent, _request, _process: {"status": "started"},
    )

    result = background_dispatch._start_background_dispatch(agent, [task.id])

    assert result["status"] == "started"
    assert events[:3] == ["launching", "running", "poll"]


def test_background_process_reaper_waits_child_and_records_exit():
    """成功启动的后台派工子进程必须由父进程主动 wait，不能留下 zombie。"""
    import agent_py_agent.agent.agent_core.orchestration.background.dispatch as background_dispatch

    agent = SimpleNamespace()
    launch_id = "launch-reap"
    background_dispatch._remember_background_dispatch(agent, launch_id, ["child-1"], "pid:pending")
    request = background_dispatch._BackgroundDispatchRequest(
        agent=agent,
        run_ids=["child-1"],
        launch_id=launch_id,
        router=object(),
        cfg=object(),
        params=object(),
    )
    with background_dispatch._BackgroundProcessWaitOwner(agent, request) as owner:
        process = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        owner.bind(process)
    deadline = time.time() + 5
    while time.time() < deadline:
        if agent._background_subagent_dispatches[launch_id]["status"] != "running":
            break
        time.sleep(0.01)

    recorded = agent._background_subagent_dispatches[launch_id]
    assert recorded["status"] == "finished"
    assert recorded["returncode"] == 0
    assert process.returncode == 0
