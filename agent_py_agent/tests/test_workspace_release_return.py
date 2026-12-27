"""将本版创建的稀疏运行交给未改动的旧版，列出、实际调用工具、完成并到期回收。"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.tests._old_release_trees import child, release_1208
from agent_py_agent.tests.test_tool_turn_workspace import _prepare, _promote


_OLD = """
from datetime import datetime, timedelta, timezone
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.memory_store.retention import apply_owner_retention
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.user_space.home_runtime_query import list_task_workspaces, TaskWorkspaceQuery
from agent_py_agent.agent.conversation.task_promotion import complete_current_conversation_task
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.cli.resume_loop import _load_task_facts
home, owner, store, thread, task, root = sys.argv[1:]
ident = OwnerIdentity.local_main() if owner == "local/main" else OwnerIdentity.provider_user("feishu", owner.split("/")[-1])
paths = home_paths_with_owner(home_paths(Path(home)), resolve_owner_home(Path(home), ident))
params = RunParams(source="gateway", task_id=task, run_id=task, request_id=task, root_user_prompt="继续",
                   task_attributes={"conversation_thread_id": thread, "conversation_task_id": task})
work = Path(root) / "work"
assert not any(p.exists() for p in (work / "task.yaml", work / "collab", Path(root) / "output", work / "timeline.jsonl"))
item, = [row for row in list_task_workspaces(paths, TaskWorkspaceQuery(query=task)) if row["root"] == root]
assert item["state"]["task_id"] == task and not item["state_load_error"] and not item["workspace_load_error"]
config = AgentConfig(my_agent_home=home, model_backend="echo", enable_plugins=False,
                     my_agent_owner_provider="local" if owner == "local/main" else "feishu",
                     my_agent_owner_kind="main" if owner == "local/main" else "user",
                     my_agent_owner_id=owner.split("/")[-1])
agent = SimpleAgent(config, paths.owner_home_dir / "workspace")
assert agent.home_paths.owner_home_dir == paths.owner_home_dir
agent.conversation_store = ConversationStore(Path(store))
from agent_py_agent.agent.agent_core.runtime_mixin import (
    RunCloseoutFacts, _bind_main_agent_authority, _settle_main_agent_run_status, settle_terminal_task_run)
params = _bind_main_agent_authority(agent, params)
agent._current_run_params = params
assert agent.conversation_store.threads.require(thread).active_task_ids == (task,)
assert agent.conversation_store.tasks.load(task).status == "active"
link = promote_current_conversation_task(agent)
assert link.task_path == root and link.status == "active"
assert (work / "task.yaml").is_file() and (work / "collab/blackboard.md").exists()
assert _load_task_facts(agent, root)["task_id"] == task
snapshot = agent.tools.runtime_snapshot(allowed_tools=["list_files"], run_id=task)
call = ToolCall(call_id="continued-read", tool_name="list_files", arguments={"path": "."}, source_protocol="native",
                run_id=task, turn_id=task, attempt_id=params.attempt_id, schema_hash=snapshot.runtime("list_files").model_spec.schema_hash)
receipt = agent.tools.execute_tool(call, write_boundary=None, runtime_snapshot=snapshot,
                                  trusted_run_context={"task_attributes": params.task_attributes})
assert receipt.result.handler_executed and receipt.result.ok, receipt.result.output
assert complete_current_conversation_task(agent, params.task_attributes, source="gateway", current_task_id=task)
assert agent.conversation_store.tasks.load(task).status == "completed"
_settle_main_agent_run_status(agent, run_id=task, attempt_id=params.attempt_id, facts=RunCloseoutFacts("ok"))
settle_terminal_task_run(agent.subagents.runtime_db, agent.conversation_store, run_id=task, task_id=task)
assert json.loads((work / "state.json").read_bytes())["status"] == "DONE"
policy = json.loads(paths.owner_retention_json.read_bytes())
policy["completed_task_days"] = 365
paths.owner_retention_json.write_text(json.dumps(policy))
later = datetime.now(timezone.utc) + timedelta(days=366)
for _ in range(32):
    report = apply_owner_retention(paths, now=later)
    assert report.ok, report.errors
    if not Path(root).exists() or not report.scan_partial:
        break
assert not Path(root).exists(), (report.scan_partial, [(a.category, str(a.path)) for a in report.actions])
assert any(json.loads(p.read_bytes()).get("task_id") == task for p in paths.owner_trash_dir.rglob("state.json"))
print(json.dumps(task))
"""


@pytest.mark.parametrize("kind", ["main", "user"])
def test_1208_lists_executes_and_retires(tmp_path, monkeypatch, kind):
    from agent_py_agent.tests.test_fr_monitor_run_pack import _toy_env

    ctx, target, wiring = _toy_env(tmp_path, monkeypatch, "local" if kind == "main" else "feishu")
    wiring.finish(ctx)
    agent = SimpleNamespace(home_paths=target.home, conversation_store=target.store, config=SimpleNamespace(),
                            root=target.root / "workspace", subagent_run_ids_for_request=lambda task_id: ())
    env = _prepare(agent, target.thread, 1024)
    root = Path(_promote(env).task_path)
    assert not (root / "work/collab").exists()
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert child(release_1208(), _OLD, env.home.root, env.home.owner_id, env.store.storage.root,
                 env.thread, env.task, root) == env.task
    assert not root.exists()
    wiring.finish(ctx)
