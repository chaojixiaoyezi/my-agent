"""新项目第一次打开待办列表，未派子代理与已有子代理都从原运行索引读取。"""
from dataclasses import asdict
from time import monotonic

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.plugin_host.gateway_pending import _current_child_approval_roots
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask, TaskStatus
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex


def _list(workspace, store, thread_id):
    return _current_child_approval_roots(workspace, store, thread_id, deadline=monotonic() + 10)


def test_first_list_in_an_existing_unused_workspace_is_complete_and_read_only(tmp_path):
    owner = tmp_path / "owners" / "local" / "main"
    workspace = owner / "workspace" / "subagents"
    workspace.mkdir(parents=True, mode=0o700)
    manager = SubAgentManager(workspace, owner_home_dir=str(owner), owner_id="local/main")
    store = ConversationStore(owner / "workspace" / "conversations")
    index = manager.persistence.run_index.path
    physically_present = index.exists()
    assert _list(workspace, store, "thread-1") == (set(), True)
    assert index.exists() == physically_present


def test_list_still_finds_the_first_published_child_of_the_thread(tmp_path):
    workspace = tmp_path / "subagents"
    workspace.mkdir(mode=0o700)
    index = SubagentRunIndex(workspace)
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "reader", "channel": "chat",
                                          "channel_conversation_id": "one", "channel_user_id": "reader"})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "root-1", "status": "active", "goal": "main"})
    task = SubAgentTask(id="child-1", root_id="root-1", parent_id="root-1", goal="first", thought="", plan=[],
                        status=TaskStatus.RUNNING)
    (workspace / task.id).mkdir(mode=0o700)
    write_json_file_atomic(workspace / task.id / "task.json", asdict(task))
    index.upsert(task)
    assert _list(workspace, store, thread.thread_id) == ({"root-1"}, True)
