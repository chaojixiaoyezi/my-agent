"""同一后台领取的不同发布者必须保留目录身份，调度工具不继承额外工作区权限。"""
import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation import host_notification_scope
from agent_py_agent.agent.conversation.background_execution import _BackgroundRunControl
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    current_claim_execution,
)
from agent_py_agent.agent.conversation.runtime import _run_params, _run_request
from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref
from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability
from agent_py_agent.tests.test_scheduler_user_action_notice import real_notice_case


def _workspace(case):
    root = case.agent.home_paths.owner_home_dir / "workspace" / "claim-project"
    root.mkdir(parents=True)
    case.store.threads.switch_workspace(case.signal.thread_id, str(root))
    return root


@pytest.mark.parametrize("explicit", [False, True], ids=["no-cwd", "bound-cwd"])
def test_required_notice_preserves_primary_claim_and_delivers_to_origin(tmp_path, monkeypatch, explicit):
    case = real_notice_case(tmp_path, monkeypatch, work="llm")
    case.agent.config.enable_tools = True
    case.backend.probe_tool_capability = lambda: ProviderToolCapability(
        provider="synthetic", endpoint="local://test", model="test", stream=False,
        native_supported=True, evidence="synthetic")
    final_response = case.backend.generate

    def generate(prompt, **kwargs):
        if case.backend.prompts:
            return final_response(prompt, **kwargs)
        case.backend.prompts.append(prompt)
        return ModelResponse(text="", backend=case.backend.name, tool_use_blocks=[
            {"id": "auth", "name": "web_fetch", "input": case.arguments}])

    case.backend.generate = generate
    root = _workspace(case) if explicit else None
    if not explicit:
        case.store.threads.update_atomic(case.signal.thread_id, lambda thread: replace(
            thread, cwd="", workspace_root="", runtime_workspace_roots=()))
        assert not case.store.threads.require(case.signal.thread_id).cwd
    evidence = []
    original = host_notification_scope.host_turn_scope

    @contextmanager
    def observe(*args, **kwargs):
        claim = current_claim_execution()
        path = claim.claims.storage.background_claim_path(claim.claim_scope_id or claim.thread_id)
        before = json.loads(path.read_bytes())
        with original(*args, **kwargs) as turn:
            evidence.append((before, json.loads(path.read_bytes())))
            yield turn

    monkeypatch.setattr(host_notification_scope, "host_turn_scope", observe)
    case.scheduler.tick(now=case.now)
    assert evidence
    for before, after in evidence:
        assert before["claim_id"] == after["claim_id"]
        assert before["runtime_authority"]["task_id"] == after["runtime_authority"]["task_id"] == case.signal.root_task_id
        if explicit:
            assert before["workspace_ref"] == after["workspace_ref"] == freeze_workspace_ref(root).to_record()
        else:
            assert "workspace_ref" not in before and "workspace_ref" not in after
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]["delivery_status"] == "sent"
    assert len(case.calls) == len(case.channels.attempts) == 1
    context, envelope, receipt = case.channels.attempts[0]
    assert context.target == case.actor.actor_id and context.thread_id == case.thread.thread_id
    assert receipt.delivery_status == "sent"
    notices = [row for row in case.store.messages.recent(case.thread.thread_id, limit=0)
               if row.metadata.get("background_delivery_reason") == "required_user_action"]
    assert [row.content for row in notices] == [envelope.content]


@pytest.mark.parametrize("publisher", ["execution", "precheck", "tool_work"])
@pytest.mark.parametrize("replaced", [False, True], ids=["same-inode", "new-inode"])
def test_scheduler_publishers_use_claim_identity_without_granting_workspace(tmp_path, monkeypatch, publisher, replaced):
    from agent_py_agent.agent.agent_core import tool_only_execution
    from agent_py_agent.agent.scheduler import execution, precheck, tool_work

    case = real_notice_case(tmp_path, monkeypatch, work="no")
    service = case.agent.scheduler_service
    claim = service.claim_wake(case.signal, now=case.now).claim
    root = _workspace(case)
    thread = case.store.threads.require(case.signal.thread_id)
    row = case.store.claims.acquire({"thread_id": thread.thread_id, "task_id": claim.run_id, "reason": "scheduled_job_due"})
    path = case.store.claims.storage.background_claim_path(thread.thread_id)
    kwargs = {"thread_id": thread.thread_id, "task_id": claim.run_id, "reason": "scheduled_job_due"}
    binding = {"invocation_run_id": claim.run_id, "task_id": claim.run_id, "run_id": claim.run_id,
               "agent_run_id": "main", "attempt_id": "primary"}
    secondary = {**binding, "attempt_id": "secondary"}

    class Published(Exception):
        pass

    def publish(params):
        assert params.workspace_ref is None
        assert params.conversation_task_binding_callback.bind_runtime_authority(secondary)
        raise Published

    with bind_claim_execution(ClaimExecutionBinding(case.store.claims, thread.thread_id, row["claim_id"], thread.thread_id)):
        params = _run_params(thread.thread_id, _run_request(kwargs), case.agent, thread=thread)
        assert params.workspace_ref == freeze_workspace_ref(root)
        primary = _BackgroundRunControl(params.request_id, None, workspace_ref=params.workspace_ref)
        assert primary.bind_runtime_authority(binding)
        before = path.read_bytes()
        if replaced:
            root.rename(root.with_name("retired-project"))
            root.mkdir()
            assert freeze_workspace_ref(root).root_identity != params.workspace_ref.root_identity
        expectation = pytest.raises(ValueError, match="不能切换已冻结的工作目录") if replaced else pytest.raises(Published)
        with expectation:
            if publisher == "execution":
                monkeypatch.setattr(service.monitor_pool, "submit", lambda *_args, run_params, **_kwargs: publish(run_params))
                execution.execute_scheduled_target(case.agent, service, claim, case.signal, kwargs)
            elif publisher == "precheck":
                monkeypatch.setattr(tool_only_execution, "execute_read_only_tool", lambda _, params, **_kwargs: publish(params))
                precheck._execute_read_only(case.agent, claim, {"tool_name": "web_fetch", "arguments": {}}, run_kwargs=kwargs)
            else:
                monkeypatch.setattr(tool_only_execution, "execute_tool_work", lambda _, params, **_kwargs: publish(params))
                tool_work.execute_scheduled_tool(case.agent, service, claim, case.signal, kwargs)
        if replaced:
            assert path.read_bytes() == before
        else:
            current = json.loads(path.read_bytes())
            assert current["runtime_authority"]["attempt_id"] == "secondary"
            assert current["workspace_ref"] == params.workspace_ref.to_record()
