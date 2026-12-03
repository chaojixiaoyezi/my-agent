"""定时子代理冷恢复后，候选仍受原固定模型和本用户的授权约束。"""

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_policy import create_task_attributes
from agent_py_agent.agent.conversation.model_execution_scope import execute_local_model_operation
from agent_py_agent.agent.conversation.runtime import _run_params, _run_request
from agent_py_agent.agent.runtime_context import (
    restore_current_subagent_context,
    set_current_subagent_context,
)
from agent_py_agent.agent.scheduler.execution import scheduled_model_scope
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.settings.decision_settings_schema import CHILD_MODEL_CANDIDATES_KEY
from agent_py_agent.agent.settings.model_profiles import ModelProfileError
from agent_py_agent.agent.settings.model_scope import current_model_selection
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.tests.test_decision_settings import patch
from agent_py_agent.tests.test_model_profiles import add
from agent_py_agent.tests.test_thread_model_selection import host_with_store


def _open_host(root, owner):
    host = host_with_store(root, owner)
    home = root / "homes" / owner
    home.mkdir(parents=True, exist_ok=True)
    host.home_paths.owner_home_dir = home
    host.subagents = SubAgentManager(
        root / "runs" / owner, conversation_store=host.conversation_store, owner_id=owner,
        owner_home_dir=str(home), execution_mode="managed",
    )
    return host


def _denied(host, profile_id):
    with pytest.raises(ModelProfileError) as failure:
        create_task_attributes({"model": profile_id}, host)
    assert failure.value.reason == "child_model_scope_denied"
    assert failure.value.error_code == "TOOL_PERMISSION_DENIED"


def _scheduled_child(host, profiles, mode):
    owner = host.home_paths.owner_id
    store = host.conversation_store
    origin = execute_local_model_operation(host, "session", "select", {"profile_id": profiles["origin"]})["thread_id"]
    repo = SchedulerRepository(host.home_paths.owner_home_dir / "jobs", owner_provider="local", owner_kind="user", owner_id=owner)
    host.scheduler_repository = repo
    service = SchedulerService(repo, conversation_store=store)
    repo.create_job(SchedulerJobCreateRequest(
        name="定时核对资料", prompt="核对资料", thread_id=origin, now=900,
        execution={"mode": mode, "model_policy": "fixed", "profile_id": profiles["fixed"]},
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
    ))
    wake_id, = service.enqueue_ready_runs(now=1000)
    signal = store.wakes.pending_one(wake_id)
    claim = service.claim_wake(signal, now=1000).claim
    assert claim is not None
    try:
        thread = store.threads.require(signal.thread_id)
        assert (thread.thread_id == origin) == (mode == "followup")
        request = _run_request({"thread_id": signal.thread_id, "task_id": signal.root_task_id,
                                "reason": signal.reason, "wake_signal": signal.to_dict(), "now": 1000})
        with scheduled_model_scope(host, thread, request):
            assert current_model_selection(host).selection_source == "scheduler_fixed"
            host._current_run_params = _run_params(signal.thread_id, request, host, thread=thread)
            _denied(host, profiles["origin"])
            return host.subagents.create_run(
                goal="一级核对", owner=owner, attributes=create_task_attributes({}, host),
                parent_id=signal.root_task_id, root_id=signal.root_task_id, depth=1,
            ).id
    finally:
        assert service.release(claim, now=1001)


@pytest.mark.parametrize("mode", ["followup", "isolated"])
def test_fixed_model_survives_reopening_owner_and_child(tmp_path, monkeypatch, mode):
    monkeypatch.setattr("agent_py_agent.agent.backends.get_backend", lambda kind, cfg: SimpleNamespace(model_name=cfg.model_name))
    catalogs = {}
    for owner in ("alice", "bob"):
        host = _open_host(tmp_path, owner)
        catalogs[owner] = {name: add(host, model_name=name)[0] for name in ("origin", "fixed", "candidate", "excluded")}

    # 两个用户共享配置根与模型显示名，私有档案编号不同。
    for owner, other in (("alice", "bob"), ("bob", "alice")):
        profiles = catalogs[owner]
        foreign = catalogs[other]["candidate"]
        assert foreign != profiles["candidate"]
        child_id = _scheduled_child(_open_host(tmp_path, owner), profiles, mode)

        host = _open_host(tmp_path, owner)
        child = host.subagents.load(child_id)
        thread = host.conversation_store.threads.require(child.agent_thread_id)
        assert thread.model_profile_id == profiles["fixed"] and current_model_selection(host) is None
        previous = set_current_subagent_context(host, run_id=child_id)
        try:
            assert create_task_attributes({}, host)["host_model_profile.v1"]["profile_id"] == profiles["fixed"]
            _denied(host, profiles["origin"])
            _denied(host, profiles["candidate"])
            patch(host, {CHILD_MODEL_CANDIDATES_KEY: [profiles["candidate"], profiles["excluded"]]})
            patch(host, {CHILD_MODEL_CANDIDATES_KEY: [profiles["candidate"]]}, scope="thread", thread_id=thread.thread_id)
            _denied(host, profiles["excluded"])
            with pytest.raises(ModelProfileError):
                create_task_attributes({"model": foreign}, host)
            grandchild_id = host.subagents.create_run(
                goal="二级核对", owner=owner, attributes=create_task_attributes({"model": "candidate"}, host),
                parent_id=child_id, root_id=child.root_id, depth=2,
            ).id
        finally:
            restore_current_subagent_context(host, previous)

        reopened = _open_host(tmp_path, owner)
        grandchild = reopened.subagents.load(grandchild_id)
        leaf = reopened.conversation_store.threads.require(grandchild.agent_thread_id)
        assert grandchild.parent_id == child_id and leaf.metadata["parent_agent_thread_id"] == thread.thread_id
        assert leaf.owner_id == owner and leaf.model_profile_id == profiles["candidate"]
