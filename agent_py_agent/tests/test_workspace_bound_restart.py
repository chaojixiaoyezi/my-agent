"""网关已确认任务后中断，用户在恢复中追问，补充输入和工具仍归同一活动任务。"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import (
    queue_service,
    read_json_file,
    recovery,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    steer_active_conversation_if_running,
)
from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_next_input_during_restart(tmp_path, monkeypatch, owner):
    cmd = ("from pathlib import Path; from agent_py_agent.tests.test_workspace_first_registration import _interrupt; "
           "import sys; _interrupt(Path(sys.argv[1]), sys.argv[2], 'gateway')")
    child = subprocess.run([sys.executable, "-c", cmd, str(tmp_path), owner], timeout=50)
    assert child.returncode == -signal.SIGKILL
    rid, runs, task = json.loads((tmp_path / "first").read_text())
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        report = recovery.recover_gateway_processing_requests(paths, startup=True, agent=agent)
        assert report["requeued"] == 1
        pending = paths.inbox / f"{rid}.json"
        row = read_json_file(pending)
        eligible = row["not_before_at"]
        person = request_worker._resolve_request_agent(agent, row)
        store = person.conversation_store
        thread = store.threads.require(json.loads(Path(task).read_bytes())["thread_id"])
        identity = (OwnerIdentity.local_main() if owner == "tui"
                    else OwnerIdentity.provider_user("feishu", thread.owner_id.split("/")[-1]))
        model = _Model("tool")
        calls, inputs, seen = [], [], []
        execute = ListFilesTool.execute
        question = "请继续把这层目录列出来"

        def observed(tool, params):
            result = execute(tool, params)
            calls.append((bool(seen), result.ok))
            return result

        def reply(request):
            if question in json.dumps(request.payload, ensure_ascii=False) and not seen:
                seen.append(True)
                model.hold = "tool"
            response = model(request)
            if model.main_calls == 1 and not inputs:
                target = read_gateway_execution_target(paths, store, thread.thread_id)
                assert target is not None
                route = thread.channel_bindings[0]
                scope = GatewayControlScope(thread.canonical_user_id, route.channel, route.channel_conversation_id,
                                            resolved_owner=identity, metadata={"message_id": "during-restart",
                                            "expected_turn_id": target.turn_id, "expected_execution": target.to_dict()})
                inputs.append(steer_active_conversation_if_running(agent, paths, message=question, scope=scope))
            return response

        monkeypatch.setattr(ListFilesTool, "execute", observed)
        monkeypatch.setattr(http, "post_json", reply)
        monkeypatch.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible if now is None else now)
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        answer = read_json_file(paths.terminal / pending.name)["terminal_response"]
        assert inputs and inputs[0] and inputs[0].ok, (inputs, answer)
        assert answer["ok"] and "RESUMED" in answer["response"], answer
        assert seen == [True] and calls[-1:] == [(True, True)] and all(ok for _, ok in calls), (seen, calls, answer)
        root, = Path(runs).glob("*/*")
        link, = Path(task).parent.glob("*.json")
        assert link == Path(task)
        assert json.loads(link.read_bytes())["task_path"] == str(root)
        assert json.loads((root / "work/state.json").read_bytes())["status"] == "DONE"
