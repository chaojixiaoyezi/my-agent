"""目标链接被标为中断后进程退出，原唤醒和新消息都要刷新同一目录的本轮身份。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    FakeDeliveryService,
    goal_runtime,
    task_promotion,
)
from agent_py_agent.agent.gateway_parts import read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_workspace_first_registration import _submit


def _stop_with_goal(root, owner, mode):
    host = _owner_agent(root, owner)
    paths = gateway_paths(host)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        _, pending, _ = _submit(paths, owner, "建立会话")
        message = read_json_file(pending)
        person = request_worker._resolve_request_agent(host, message)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(http, "post_json", _Model(None))
            _drive(host, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        store = person.conversation_store
        thread, = store.threads.list(limit=2)
        goal = store.goals.create({"thread_id": thread.thread_id, "objective": "列出目录并核对文件"})
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": goal.task_id, "goal": goal.objective,
                          "work_kind": "goal", "status": "active"})
        params = RunParams(source="gateway", request_id="first-message", task_id=goal.task_id, run_id="first-run",
                           root_user_prompt=goal.objective, task_attributes={
                               "conversation_thread_id": thread.thread_id, "conversation_task_id": goal.task_id,
                               "thread_goal_id": goal.goal_id})
        person._current_run_params = params
        link = task_promotion.promote_work_tool(person, params)
        assert link.task_path
        store.tasks.update_status({"task_id": goal.task_id, "status": "interrupted"})
        if mode == "wake":
            goal_runtime.raise_goal_continuation_wake(store, goal)
        (root / "goal").write_text(json.dumps([message, thread.thread_id, goal.task_id, link.task_path]))
        os.kill(os.getpid(), signal.SIGKILL)


@pytest.mark.parametrize("owner", ["tui", "feishu"])
@pytest.mark.parametrize("mode", ["wake", "message"])
def test_interrupted_goal_runs_first_tool_after_restart(tmp_path, owner, mode, monkeypatch):
    cmd = ("from pathlib import Path; import sys; "
           "from agent_py_agent.tests.test_workspace_goal_restart import _stop_with_goal; "
           "_stop_with_goal(Path(sys.argv[1]), sys.argv[2], sys.argv[3])")
    child = subprocess.run([sys.executable, "-c", cmd, str(tmp_path), owner, mode], timeout=60)
    assert child.returncode == -signal.SIGKILL
    message, thread, task, root = json.loads((tmp_path / "goal").read_text())
    host = _owner_agent(tmp_path, owner)
    paths = gateway_paths(host)
    work = Path(root) / "work"
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        person = request_worker._resolve_request_agent(host, message)
        store = person.conversation_store
        assert store.goals.load(thread, task_id=task).status == "active"
        assert store.tasks.load(task).status == "interrupted"
        assert json.loads((work / "run_workspace.json").read_bytes())["run_id"] == "first-run"
        from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_turn_params

        goal = store.goals.load(thread, task_id=task)
        attrs = {"conversation_thread_id": thread, "conversation_task_id": task, "thread_goal_id": goal.goal_id}
        candidate = RunParams(source="gateway", request_id="next-message", task_id=task, run_id="next-run",
                              task_attributes=attrs)
        link = store.tasks.load(task)
        probe = goal_runtime.new_request_for_interrupted_goal
        assert probe(person, store, candidate, link)
        assert not probe(person, store, candidate, replace(link, status="cancelled"))
        assert not probe(person, store, replace(candidate, task_attributes=dict(attrs, thread_goal_id="stale")), link)
        with pytest.raises(InterruptedError):
            _bind_main_agent_turn_params(person, "原执行片", replace(candidate, request_id="first-message"))
        with monkeypatch.context() as patch:
            patch.setattr(type(person.subagents.runtime_db), "main_agent_run_stop_fenced", lambda repo, key: key == task)
            with pytest.raises(InterruptedError):
                _bind_main_agent_turn_params(person, "已停止", candidate)
        with monkeypatch.context() as patch:
            patch.setattr(store.goals, "load", lambda thread_id, task_id: replace(goal, status="paused"))
            with pytest.raises(InterruptedError):
                _bind_main_agent_turn_params(person, "已暂停", candidate)
        assert store.tasks.load(task).status == "interrupted"
        calls, activated = [], []
        execute = ListFilesTool.execute
        promote = task_promotion.promote_work_tool

        def start(agent, params):
            result = promote(agent, params)
            current = agent._current_run_params
            activated.append((current.request_id, current.run_id, bool(result)))
            return result

        def observed(tool, params):
            result = execute(tool, params)
            identity = json.loads((work / "run_workspace.json").read_bytes())
            state = json.loads((work / "state.json").read_bytes())
            calls.append((result.ok, identity["request_id"], identity["run_id"], state["primary_run_id"]))
            return result

        monkeypatch.setattr(task_promotion, "promote_work_tool", start)
        monkeypatch.setattr(ListFilesTool, "execute", observed)
        monkeypatch.setattr(http, "post_json", _Model("tool"))
        if mode == "message":
            _, pending, _ = _submit(paths, owner, "继续列目录")
            _drive(host, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
            result = read_json_file(paths.terminal / pending.name)["terminal_response"]
            assert result["ok"], result
        else:
            runtime = BackgroundMainAgentRuntime(agent=person, store=store, channels=FakeDeliveryService())
            scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
            assert [wake.reason for wake in store.wakes.pending()] == ["thread_goal_continue"]
            result = scheduler.tick()
        assert len(activated) == 1 and activated[0][2], (activated, result)
        request, run, _ = activated[0]
        assert request != "first-message" and run != "first-run"
        assert calls == [(True, request, run, run)], (calls, result)
        assert store.tasks.load(task).task_path == root
