"""完成证明必须来自真实claim/SQLite/SessionTask；聊天JSON不是来源。"""
import sys
import time
from dataclasses import replace
from types import ModuleType, SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.business_contracts import (
    BusinessContextIntent,
    BusinessExecutionContext,
)
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture
def completed_host(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    source = store.threads.create(owner_id="owner")
    target = store.threads.create(owner_id="owner")
    task = store.session_tasks.create(SessionTaskDraft(source.thread_id, target.thread_id, "work", dedupe_key="work"),
        business_context_intent=BusinessContextIntent("owner", "space-A", None, None),
        business_context_factory=lambda identifier: BusinessExecutionContext("owner", "space-A", None, identifier,
                                      1, None, (), (), "business-context.v1"))
    context = BusinessExecutionContext.from_dict(task.metadata["business_context"])
    repo = RuntimeRepository(tmp_path / "runtime.db")
    record = repo.record_run_creation(owner_id="owner", run_id="actual-run", attempt_status="running",
        task_run_metadata={"business_context": context.to_dict(), "session_task_ref": task.task_id})
    store.session_tasks.bind_execution(task.task_id, task_run_id=record["task_run_id"], target_thread_id=target.thread_id)
    claim = store.claims.acquire({"thread_id": target.thread_id, "lease_seconds": 300, "now": time.time(), "reason": "session_task"})
    binding = ClaimExecutionBinding(store.claims, target.thread_id, claim["claim_id"], target.thread_id)
    host = SimpleNamespace(conversation_store=store, home_paths=SimpleNamespace(owner_id="owner"), subagents=SimpleNamespace(runtime_db=repo))
    params = SimpleNamespace(source="background_main_agent", business_context=context, run_id="actual-run", attempt_id=record["attempt_id"])
    candidate = SimpleNamespace(tool_rounds=6, archive_tool_calls=[{"tool": "read", "ok": True}], source="background_main_agent",
        run_id=params.run_id, task_id=record["task_id"], task_attributes={"conversation_thread_id": target.thread_id},
        user_prompt="核对资料", final_response=SimpleNamespace(text="已核对"), do_save=False)
    authority = {"invocation_run_id": "invocation", "task_id": record["task_id"], "run_id": "actual-run",
                 "agent_run_id": record["agent_run_id"], "attempt_id": record["attempt_id"]}
    calls = []
    bridge = ModuleType("agent_py_agent.agent.capability.task_learning_bridge")
    def enqueue_completed_task_learning(*, completion, host):
        from agent_py_agent.agent.conversation.session_tasks import verify_trusted_task_completion
        assert verify_trusted_task_completion(host, completion) is True
        calls.append(completion)
        return {"status": "enqueued", "reason": "accepted"}
    bridge.enqueue_completed_task_learning = enqueue_completed_task_learning
    monkeypatch.setitem(sys.modules, bridge.__name__, bridge)
    return host, task, params, candidate, binding, authority, calls


def _stage_and_finish(data):
    from agent_py_agent.agent.conversation.session_tasks import stage_background_learning_candidate
    host, task, params, candidate, binding, authority, calls = data
    host.conversation_store.session_tasks.bind_turn(task.task_id, turn_id="input-turn")
    with bind_claim_execution(binding):
        publish_claim_runtime_authority(authority)
        stage_background_learning_candidate(host, params=params, candidate=candidate)
    host.subagents.runtime_db.settle_agent_run(agent_run_id=authority["agent_run_id"], status="done", attempt_id=params.attempt_id)
    host.conversation_store.session_tasks.advance(task.task_id, SessionTaskUpdate(status="done", result_refs=("result",)))


def test_canonical_completion_then_enqueue_once_and_replay_without_live_memory(completed_host):
    from agent_py_agent.agent.conversation.session_tasks import (
        confirm_background_task_completion,
        retry_completed_task_learning,
    )
    host, task, params, candidate, binding, authority, calls = completed_host
    _stage_and_finish(completed_host)
    with bind_claim_execution(binding):
        completion = confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id)
    assert completion.task_id == task.task_id and completion.task_id != authority["task_id"]
    assert completion.claim_ref == binding.claim_id and completion.tool_rounds == 6
    assert completion.source_kind == "background_main_agent"
    assert retry_completed_task_learning(host, task.task_id)["status"] == "enqueued"
    assert retry_completed_task_learning(host, task.task_id)["status"] == "enqueued"
    assert len(calls) == 1
    assert calls[0].space_id == "space-A"


def test_unfinished_or_cancelled_never_mints_trusted_completion(completed_host):
    from agent_py_agent.agent.conversation.session_tasks import confirm_background_task_completion
    host, task, params, candidate, binding, authority, calls = completed_host
    with bind_claim_execution(binding):
        publish_claim_runtime_authority(authority)
        assert confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id) is None
        host.conversation_store.session_tasks.advance(task.task_id, SessionTaskUpdate(status="cancelled"))
        assert confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id) is None
    assert calls == []


def test_fake_context_wrong_attempt_and_expired_claim_cannot_complete(completed_host):
    from agent_py_agent.agent.conversation.session_tasks import (
        confirm_background_task_completion,
        stage_background_learning_candidate,
        verify_trusted_task_completion,
    )
    host, task, params, candidate, binding, authority, calls = completed_host
    _stage_and_finish(completed_host)
    with pytest.raises((ValueError, PermissionError)):
        with bind_claim_execution(replace(binding, claim_id="forged")):
            confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id)
    with pytest.raises((ValueError, PermissionError)):
        with bind_claim_execution(binding):
            confirm_background_task_completion(host, run_id=params.run_id, attempt_id="wrong")
    with bind_claim_execution(binding):
        completion = confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id)
    assert verify_trusted_task_completion(host, replace(completion, owner_id="foreign")) is False
    assert verify_trusted_task_completion(host, {**completion.to_dict(), "trusted": True}) is False


def test_queue_failure_retains_original_pending_obligation(completed_host, monkeypatch):
    from agent_py_agent.agent.conversation.session_tasks import (
        confirm_background_task_completion,
        retry_completed_task_learning,
    )
    host, task, params, candidate, binding, authority, calls = completed_host
    _stage_and_finish(completed_host)
    with bind_claim_execution(binding):
        confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id)
    bridge = sys.modules["agent_py_agent.agent.capability.task_learning_bridge"]
    original = bridge.enqueue_completed_task_learning
    def fail(**kwargs):
        raise OSError("queue write failed")
    monkeypatch.setattr(bridge, "enqueue_completed_task_learning", fail)
    with pytest.raises(OSError):
        retry_completed_task_learning(host, task.task_id)
    assert host.conversation_store.session_tasks.require(task.task_id).metadata["task_learning_enqueue"]["status"] == "pending"
    monkeypatch.setattr(bridge, "enqueue_completed_task_learning", original)
    assert retry_completed_task_learning(host, task.task_id)["status"] == "enqueued"


def _native_learning_threads(agent):
    """仿真原本地入口身份，执行核权不能只靠owner_id或业务正文补造来源。"""
    def create(name):
        return agent.conversation_store.threads.get_or_create({
            "channel": "chat", "channel_conversation_id": name, "channel_user_id": "local-agent",
            "canonical_user_id": "local-agent", "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        })
    return create("learning-source"), create("learning-target")




def test_completion_wake_publish_failure_repairs_same_original_proof_after_restart(completed_host, monkeypatch):
    from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime
    from agent_py_agent.agent.conversation.session_tasks import (
        confirm_background_task_completion,
        repair_completed_task_learning_wake,
    )
    host, task, params, candidate, binding, authority, calls = completed_host
    _stage_and_finish(completed_host)
    original = host.conversation_store.wakes.raise_signal
    def fail(*args, **kwargs):
        raise OSError("wake publication EIO")
    monkeypatch.setattr(host.conversation_store.wakes, "raise_signal", fail)
    with bind_claim_execution(binding), pytest.raises(OSError):
        confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id)
    saved = host.conversation_store.session_tasks.require(task.task_id)
    assert saved.metadata["task_learning_enqueue"]["status"] == "pending"
    monkeypatch.setattr(host.conversation_store.wakes, "raise_signal", original)
    reopened = SimpleNamespace(conversation_store=ConversationStore(host.conversation_store.storage.root),
        subagents=host.subagents, home_paths=host.home_paths,
        run=lambda *a, **k: pytest.fail("queue repair must not call model"))
    first = repair_completed_task_learning_wake(reopened, task.task_id)
    assert repair_completed_task_learning_wake(reopened, task.task_id).wake_signal_id == first.wake_signal_id
    report = BackgroundMainAgentRuntime(agent=reopened, store=reopened.conversation_store).run_once({
        "thread_id": task.target_thread_id, "reason": "task_learning_completion", "wake_signal": first.to_dict()})
    assert report.wake_handled is True and report.delivery_reason == "task_learning_queue_only"
    assert len(calls) == 1






def test_r3_staging_reuses_first_bounded_redacted_material(completed_host, monkeypatch):
    import hashlib
    import json

    from agent_py_agent.agent.capability import skill_learning_request as material_builder
    from agent_py_agent.agent.conversation.session_tasks import stage_background_learning_candidate

    host, task, params, candidate, binding, authority, _calls = completed_host
    candidate.user_prompt = "password=not-a-real-test-password\n" + "p" * 4000
    candidate.final_response = SimpleNamespace(text="token=not-a-real-test-token\n" + "r" * 4000)
    candidate.archive_tool_calls = [{"tool": "read_file", "ok": True, "tool_round": n,
        "model_parameters": {"path": str(n) + "x" * 400, "password": "not-a-real-test-password"},
        "output": "RAW_OUTPUT_MUST_NOT_PERSIST", "evidence_refs": ["evidence"]} for n in range(100)]
    expected_digest = hashlib.sha256(json.dumps(candidate.archive_tool_calls, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with bind_claim_execution(binding):
        publish_claim_runtime_authority(authority)
        monkeypatch.setattr(material_builder, "utc_now", lambda: "first-created-at")
        stage_background_learning_candidate(host, params=params, candidate=candidate)
        first = host.conversation_store.session_tasks.require(task.task_id).metadata["task_learning_candidate"]
        monkeypatch.setattr(material_builder, "utc_now", lambda: "later-created-at")
        candidate.user_prompt = "A repeated callback must not replace the first material."
        stage_background_learning_candidate(host, params=params, candidate=candidate)
        assert host.conversation_store.session_tasks.require(task.task_id).metadata["task_learning_candidate"] == first
        candidate.archive_tool_calls.append({"tool": "different"})
        with pytest.raises(ValueError, match="COMPLETION_CANDIDATE_CONFLICT"):
            stage_background_learning_candidate(host, params=params, candidate=candidate)
    material = first["request_material"]
    assert first["trajectory_digest"] == material["trajectory_digest"] == expected_digest
    assert material["created_at"] == "first-created-at"
    assert len(material["user_prompt"]) == len(material["final_response"]) == 3000
    assert material["tool_calls_total"] == 100 and len(material["tool_trace"]) == 80
    assert all(len(row["args"]) <= 300 for row in material["tool_trace"])
    assert not any(value in json.dumps(first) for value in (
        "not-a-real-test-password", "not-a-real-test-token", "RAW_OUTPUT_MUST_NOT_PERSIST"))






def test_staged_tool_activity_cannot_replace_terminal_runtime_proof(completed_host):
    """六轮候选与活跃claim只证明执行中，不可签发可信完成或进入学习FIFO。"""
    from agent_py_agent.agent.conversation.session_tasks import (
        confirm_background_task_completion,
        stage_background_learning_candidate,
    )
    host, task, params, candidate, binding, authority, calls = completed_host
    host.conversation_store.session_tasks.bind_turn(task.task_id, turn_id="input-turn")
    with bind_claim_execution(binding):
        publish_claim_runtime_authority(authority)
        stage_background_learning_candidate(host, params=params, candidate=candidate)
        assert confirm_background_task_completion(host, run_id=params.run_id, attempt_id=params.attempt_id) is None
    saved = host.conversation_store.session_tasks.require(task.task_id)
    assert saved.status == "accepted"
    assert "trusted_task_completion" not in saved.metadata
    assert "task_learning_enqueue" not in saved.metadata
    assert calls == []
