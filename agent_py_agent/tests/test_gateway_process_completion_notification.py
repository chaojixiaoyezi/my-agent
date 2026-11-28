"""真实宿主在规范进程记录上发布、确认和去重退出通知。"""

import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.process_events import (
    process_completion_target,
    reconcile_process_completions,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.process_registry import (
    BackgroundProcess,
    capture_process_birth_token,
)
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope
from agent_py_agent.agent.tooling.process_session_records import PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)


def _completed(agent):
    session_id = "bg-original-completion"
    home = agent.home_paths.owner_home_dir
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "completion-user",
            "channel": "test",
            "channel_conversation_id": "completion-original-thread",
        }
    )
    params = SimpleNamespace(
        context_scope="conversation",
        run_id="original-process-task",
        task_id="original-process-task",
        task_attributes={
            "conversation_thread_id": thread.thread_id,
            "conversation_task_id": "original-process-task",
        },
    )
    target = process_completion_target(agent, params)
    root = process_session_store_root(home, home)
    access = ProcessAccessScope(agent.home_paths.owner_id, thread.thread_id, str(home))
    proc = BackgroundProcess(
        session_id,
        "synthetic",
        99999999,
        1.0,
        access_scope=access,
        pid_birth_token="host-birth",
        status="exited",
        exit_code=0,
        finished_at=2.0,
        completion_target=target,
        store_root=str(root),
    )
    proc.persisted_snapshot = {"schema": "managed_process_session.v1"}
    payload = proc.to_record()
    payload.update(
        schema=PROCESS_SESSION_SCHEMA,
        revision=0,
        activation_scope=None,
        retain_until_consumed=False,
        execution_scope={
            "owner_home": str(home),
            "thread_id": thread.thread_id,
            "root_task_id": "original-process-task",
            "run_id": "original-process-task",
            "attempt_id": "original-attempt",
        },
        launcher_pid=os.getpid(),
        launcher_birth_token=capture_process_birth_token(os.getpid()),
        child_pid=99999998,
        child_pid_birth_token="child-birth",
        reserved_at=1.0,
        child_launch_started=True,
        handoff_confirmed=True,
        stop_requested=False,
    )
    authority = ProcessSessionStore(root)
    return authority, authority.write(payload), thread


@pytest.mark.parametrize("enabled,stopped", [(True, False), (False, False), (True, True)])
def test_canonical_completion_is_acknowledged_once_on_original_thread(tmp_path, enabled, stopped):
    agent = SimpleAgent(
        AgentConfig(
            my_agent_home=str(tmp_path / "home"),
            model_backend="echo",
            background_process_notifications=True,
        ),
        tmp_path / "workspace",
    )
    authority, record, thread = _completed(agent)
    assert record["completion_target"]["thread_id"] == thread.thread_id
    agent.config.background_process_notifications = enabled
    if stopped:
        authority.write({**record, "stop_requested": True})
    before = authority.load(record["session_id"]).record
    assert reconcile_process_completions(agent) == int(enabled and not stopped)
    assert reconcile_process_completions(agent) == 0
    wakes = agent.conversation_store.wakes.pending()
    assert len(wakes) == int(enabled and not stopped)
    final = authority.load(record["session_id"]).record
    if not enabled:
        assert final == before
    elif stopped:
        assert final["completion_notice_id"] == "explicit_stop"
    else:
        assert final["completion_notice_id"] and wakes[0].thread_id == thread.thread_id
