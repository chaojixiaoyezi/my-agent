import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.retired_business import SESSION_SPACE_KEY
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)


@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_upgrade_archives_an_orphaned_assignment_and_keeps_original_session(tmp_path, channel):
    identity = (OwnerIdentity.local_main() if channel == "chat"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    home = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, identity))
    store = ConversationStore(home.owner_home_dir / "conversations")
    binding = {"channel": channel, "channel_conversation_id": "fixture-chat", "channel_user_id": "fixture-user",
               "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)}
    thread = store.threads.get_or_create(binding)
    data = {SESSION_SPACE_KEY: {"owner_id": home.owner_id, "actors": {"fixture": {"space_id": "old", "revision": 2}}},
            "route_mode.v1": {"owner_id": home.owner_id, "actors": {}}}
    saved = store.threads.update_atomic(thread.thread_id, lambda row: replace(row, metadata=data | row.metadata))
    task = SessionTask("old-assignment", thread.thread_id, "thread-bg-" + "a" * 32, "", status="accepted",
                       dedupe_key="original-key", task_run_id="original-run")
    store.storage.session_tasks_dir.mkdir(exist_ok=True)
    (store.storage.session_tasks_dir / "old-assignment.json").write_text(json.dumps(task.to_dict()))
    catalog = home.owner_home_dir / "data" / "business" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"owner_id": home.owner_id, "spaces": {"old": {"name": "Fixture"}}}))

    archive = home.owner_home_dir / "data" / "retired_business" / "v1"
    receipt = archive / "receipt.json"
    for _ in range(6):
        run_owner_retention_if_due(home)
        if receipt.exists() and json.loads(receipt.read_bytes())["state"] == "complete":
            break
    result = json.loads(receipt.read_bytes())
    assert result["state"] == "complete"
    assert result["session_selection"] == "default"
    assert store.threads.require(thread.thread_id) == saved
    closed = store.session_tasks.require(task.task_id)
    assert closed.status == "failed"
    assert closed.failure_code == "BUSINESS_RETIREMENT_EFFECT_UNKNOWN"
    assert closed.metadata["effect_outcome"] == "unknown"
    assert closed.task_run_id == task.task_run_id and closed.dedupe_key == task.dedupe_key
    records = [json.loads(path.read_bytes())["record"] for path in archive.glob("records/*/*.json")]
    assignment = next(row for row in records if row.get("task_id") == task.task_id)
    assert assignment["disposition"] == "orphaned"
    assert assignment["task_run_id"] == "original-run"
    assert assignment["dedupe_key"] == "original-key"
    assert any(row.get("selected_space") == data[SESSION_SPACE_KEY] for row in records)
    timestamp = receipt.stat().st_mtime_ns
    run_owner_retention_if_due(home)
    assert receipt.stat().st_mtime_ns == timestamp
