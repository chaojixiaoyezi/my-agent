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
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, _reply, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive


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
    rid, pending, _ = _ask(paths, agent, owner, f"用命令把 delivered 重定向到交付目录 a{step}.csv")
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
