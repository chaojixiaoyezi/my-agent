"""首个进程直接向宿主交付合同重定向。读取前不建空目录。"""
from __future__ import annotations

import json
import shlex
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core import tool_call_runtime
from agent_py_agent.agent.gateway_parts import read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import task_workspace_path
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, _reply, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_workspace_first_registration import _submit


class _Shell(_Model):
    def __init__(self, destination):
        super().__init__(None)
        self.destination = destination

    def __call__(self, request):
        response = super().__call__(request)
        if self.main_calls == 1:
            command = "printf delivered > " + shlex.quote(str(self.destination))
            return _reply(request.payload, None, ("run_command", {"command": command}), next(self.ids))
        return response


def _run(agent, paths, owner, pool, monkeypatch, step):
    rid, pending, _ = _submit(paths, owner, f"用命令把 delivered 重定向到交付目录 a{step}.csv")
    person = request_worker._resolve_request_agent(agent, read_json_file(pending))
    day = datetime.now(timezone.utc).date().isoformat()
    output = task_workspace_path(person.home_paths.owner_home_dir,
                                 person.config.workspace_task_path_template, date=day, task_name=rid) / "output"
    dest = output / f"a{step}.csv"
    assert not output.exists()
    observed = []
    finish = tool_call_runtime._finish_traced_tool_call

    def capture(runtime_request, execution, one_shot_keys):
        params = runtime_request.request.params
        observed.append((params.delivery_contract, execution.result))
        return finish(runtime_request, execution, one_shot_keys)

    with monkeypatch.context() as patch:
        patch.setattr(tool_call_runtime, "_finish_traced_tool_call", capture)
        patch.setattr(http, "post_json", _Shell(dest))
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    answer = read_json_file(paths.terminal / pending.name)["terminal_response"]
    assert answer["ok"], answer
    assert len(observed) == 1, (observed, answer)
    contract, result = observed[0]
    assert contract["task_workspace"]["output_dir"] == str(output)
    assert result.ok and result.handler_executed, (result.error_code, result.output)
    root = Path(person.conversation_store.tasks.load(rid).task_path)
    assert dest.read_text() == "delivered"
    assert (root / "output").is_dir()
    identity = json.loads((root / "work/run_workspace.json").read_bytes())
    assert identity["delivery_contract"]["task_workspace"]["output_dir"] == str(output)
    return person, root


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_first_process_in_same_conversation(tmp_path, monkeypatch, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        _run(agent, paths, owner, pool, monkeypatch, 1)
        _run(agent, paths, owner, pool, monkeypatch, 2)


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_first_process_after_run_pack(tmp_path, monkeypatch, owner):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.tool_only_execution import execute_tool_work
    from agent_py_agent.agent.conversation.authority import CONVERSATION_WORKSPACE_TASK_ID_ATTR
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain, _toy_env
    from agent_py_agent.tests.test_tool_turn_workspace import _complete, _prepare, _promote

    ctx, target, wiring = _toy_env(tmp_path, monkeypatch, "local" if owner == "tui" else "feishu")
    wiring.finish(ctx)
    host = SimpleNamespace(home_paths=target.home, conversation_store=target.store, config=SimpleNamespace(),
                           root=target.root / "workspace", subagent_run_ids_for_request=lambda task_id: ())
    env = _prepare(host, target.thread, 1024)
    root = Path(_promote(env).task_path)
    dest = Path(env.params.delivery_contract["task_workspace"]["output_dir"]) / "after.csv"
    assert _complete(env) and _maintain(target)["packed_runs"] == 1
    assert not root.exists() and not dest.parent.exists()
    config = AgentConfig(my_agent_home=str(ctx.home), model_backend="echo", enable_plugins=False,
                         my_agent_owner_provider="local" if owner == "tui" else "feishu",
                         my_agent_owner_kind="main" if owner == "tui" else "user",
                         my_agent_owner_id=target.owner_id)
    agent = SimpleAgent(config, target.root / "workspace")
    assert agent.home_paths.owner_home_dir == env.owner
    agent.conversation_store = target.store
    params = RunParams(source="cli_run", request_id="continued", run_id="continued", task_id=env.task,
                       root_user_prompt="继续上次工作", task_attributes={
                           "conversation_thread_id": env.thread, CONVERSATION_WORKSPACE_TASK_ID_ATTR: env.task,
                           "run_workspace": env.attrs["run_workspace"]})
    receipt, output = execute_tool_work(agent, params, tool_name="run_command", arguments={
        "command": "printf delivered > " + shlex.quote(str(dest))})
    assert receipt.result.ok and receipt.result.handler_executed, (receipt.result.error_code, output)
    assert (root / "output").is_dir() and dest.read_text() == "delivered"
    events = [json.loads(row) for row in (root / "work/timeline.jsonl").read_text().splitlines()]
    assert events[0]["task_id"] == env.task and events[1]["run_id"] == "continued"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_host_process_receives_original_contract(tmp_path, kind):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.tool_only_execution import execute_tool_work
    from agent_py_agent.tests.test_fc_owner_idle_calls import _make_owner_scheduler

    _, agent, _, _, _ = _make_owner_scheduler(tmp_path, kind)
    output = agent.home_paths.owner_home_dir / "tasks" / "2025-03-08" / "original" / "output"
    params = RunParams(source="cli_run", request_id="host-run", run_id="host-run", task_id="host-run",
                       root_user_prompt="把结果写入原交付位置",
                       delivery_contract={"task_workspace": {"output_dir": str(output)}})
    assert not output.exists()
    path = output / "host.csv"
    result, _ = execute_tool_work(agent, params, tool_name="run_command",
                                  arguments={"command": "printf delivered > " + shlex.quote(str(path))})
    assert result.result.ok and result.result.handler_executed, (result.result.error_code, result.result.output)
    assert path.read_text() == "delivered"


def test_process_runtime_declarations(tmp_path):
    import sys

    from agent_py_agent.agent.plugin_runtime import DeclaredMCPClient
    from agent_py_agent.agent.tooling.controlled_exec import ControlledExecTool
    from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPToolInfo
    from agent_py_agent.agent.tooling.pty_sessions import TerminalSessionTool
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

    assert TerminalSessionTool.runtime_policy.starts_process({"action": "start", "command": "sh"})
    assert not TerminalSessionTool.runtime_policy.starts_process({"action": "read", "session_id": "pty-01"})
    assert ScriptsTool.runtime_policy.starts_process({"action": "run"})
    assert not ScriptsTool.runtime_policy.starts_process({"action": "list"})
    assert ControlledExecTool.runtime_policy.starts_process({"apply": True})
    assert not ControlledExecTool.runtime_policy.starts_process({"apply": False})
    assert not ControlledExecTool.runtime_policy.starts_process({"apply": 1})
    server = MCPServerConfig("run-service", sys.executable)
    tool = MCPToolInfo("create", "交付运行结果", {"type": "object", "properties": {}, "additionalProperties": False})
    client = DeclaredMCPClient(server, (tool,), runtime_repo=None, root=tmp_path)
    try:
        assert client.tools[0].runtime_policy.starts_process({})
    finally:
        client.stop()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_process_does_not_follow_delivery_link(tmp_path, kind):
    from agent_py_agent.agent.agent_core.run_task_workspace_writer import prepare_process_output
    from agent_py_agent.tests.test_tool_turn_workspace import _promote, _question

    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    outside = tmp_path / "unrelated"
    outside.mkdir()
    output = Path(env.params.delivery_contract["task_workspace"]["output_dir"])
    assert not (root / "output").exists() and not output.exists()
    (root / "output").symlink_to(outside, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        prepare_process_output(env.agent, env.params)
    (root / "output").unlink()
    output.parent.mkdir(parents=True)
    output.symlink_to(outside, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        prepare_process_output(env.agent, env.params)
    assert not list(outside.iterdir())
