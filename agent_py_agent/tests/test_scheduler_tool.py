from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshotEntry
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.tool import (
    ScheduleTool,
    _schedule_from_params,
    build_schedule_tool_model_spec,
)


class _Snapshot:
    def __init__(self) -> None:
        self.entry = SkillSnapshotEntry(
            stable_id="shared:reporting", name="reporting", description="日报方法",
            path="", source="shared", category="", content_sha256="a" * 64,
        )

    def resolve_reference(self, reference: str):
        return self.entry if reference in {self.entry.stable_id, self.entry.name} else None


def _agent(tmp_path, *, with_thread: bool = True, provider="feishu", kind="user", owner_id="user-1"):
    store = ConversationStore(tmp_path / "conversation")
    store.threads.write(ConversationThread(thread_id="thread-1", canonical_user_id="user-1"))
    repository = SchedulerRepository(
        tmp_path / "scheduler",
        owner_provider=provider,
        owner_kind=kind,
        owner_id=owner_id,
        default_timezone="Asia/Shanghai",
    )
    attrs = (
        {"conversation_thread_id": "thread-1", "conversation_task_id": "task-1"}
        if with_thread
        else {}
    )
    return SimpleNamespace(
        scheduler_repository=repository,
        config=SimpleNamespace(timezone="Asia/Shanghai"),
        _current_run_params=RunParams(
            request_id="request-1",
            task_id="task-1",
            task_attributes=attrs,
        ),
        current_skill_snapshot=lambda: _Snapshot(),
        conversation_store=store,
    )


def _payload(result) -> dict[str, object]:
    return json.loads(result.output)


@pytest.mark.parametrize("action", ["list", "get", "history", "status"])
def test_schedule_metadata_query_excludes_nested_content(tmp_path, monkeypatch, action):
    agent = _agent(tmp_path)
    tool = ScheduleTool(agent)
    job = _payload(tool.execute({
        "action": "create", "description": "合成监控说明", "name": "private-name", "prompt": "private-prompt",
        "schedule_kind": "every", "every_seconds": 600,
    }))["job"]
    run = {
        "run_id": "srun-1", "job_id": job["job_id"], "status": "failed",
        "error_code": "SCHEDULER_TEST_FAILURE", "delivery_status": "failed",
        "error_message": "private-error", "response": "private-response",
        "delivery_reason": "private-delivery", "started_at": 100,
    }
    monkeypatch.setattr(agent.scheduler_repository, "active_runs_by_job", lambda: ({job["job_id"]: run}, []))
    monkeypatch.setattr(agent.scheduler_repository, "history", lambda **kwargs: ([run], []))
    before = agent.scheduler_repository.store_path.read_bytes()
    result = tool.execute({"action": action, "job_id": job["job_id"], "metadata_only": True})
    assert result.ok
    assert "private-" not in result.output
    assert agent.scheduler_repository.store_path.read_bytes() == before
    data = _payload(result)
    if action != "status":
        projected = (data["runs"][0] if action == "history" else
                     (data["job"] if action == "get" else data["jobs"][0])["current_run"])
        assert projected["run_id"] == "srun-1"
        assert projected["error_code"] == "SCHEDULER_TEST_FAILURE"
        assert projected["delivery_status"] == "failed"
        assert projected["started_at"]


def test_schedule_metadata_query_sanitizes_failure_and_cannot_mutate(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    tool = ScheduleTool(agent)
    def unavailable(*args):
        raise OSError("private-path/private-prompt")
    monkeypatch.setattr(agent.scheduler_repository, "list_jobs", unavailable)
    failed = tool.execute({"action": "list", "metadata_only": True})
    assert failed.error_code == "SCHEDULER_UNAVAILABLE"
    assert "private-" not in failed.output
    assert _payload(failed)["error_code"] == "SCHEDULER_UNAVAILABLE"
    refused = tool.execute({"action": "create", "description": "合成监控说明", "metadata_only": True})
    assert not refused.ok
    assert refused.error_code == "TOOL_INVALID_ARGUMENTS"
    assert not agent.scheduler_repository.store_path.exists()


def test_schedule_tool_crud_uses_current_thread_and_hides_owner_paths(tmp_path) -> None:
    agent = _agent(tmp_path)
    tool = ScheduleTool(agent)
    created = tool.execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "日报",
            "prompt": "整理今天的工作并回复我",
            "schedule_kind": "every",
            "every_seconds": 600,
            "skill_ids": ["reporting"],
            "__tool_call_id": "call-1",
        }
    )
    assert created.ok is True
    body = _payload(created)
    job = body["job"]
    assert job["skill_refs"] == [{"stable_id": "shared:reporting", "content_sha256": "a" * 64}]
    serialized = json.dumps(body, ensure_ascii=False)
    assert "thread-1" not in serialized
    assert str(tmp_path) not in serialized

    repeated = tool.execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "日报",
            "prompt": "整理今天的工作并回复我",
            "schedule_kind": "every",
            "every_seconds": 600,
            "skill_ids": ["reporting"],
            "__tool_call_id": "call-1",
        }
    )
    assert _payload(repeated)["deduplicated"] is True

    listed = _payload(tool.execute({"action": "list"}))
    assert listed["jobs"][0]["prompt_preview"] == "整理今天的工作并回复我"
    assert "version" not in job
    assert isinstance(job["definition_generation"], int)
    paused = tool.execute(
        {
            "action": "pause",
            "job_id": job["job_id"],
            "expected_version": agent.scheduler_repository.get_job(job["job_id"])["version"],
        }
    )
    assert _payload(paused)["job"]["status"] == "paused"


def test_schedule_tool_schema_requires_absolute_iso_string_for_one_shot() -> None:
    spec = build_schedule_tool_model_spec()
    schema = spec.input_schema["properties"]["at"]
    assert schema["type"] == "string"
    assert "ISO-8601" in schema["description"]
    relative = spec.input_schema["properties"]["after_seconds"]
    assert relative["type"] == "integer"
    assert "秒" in relative["description"]


def test_relative_one_shot_is_structurally_resolved_to_absolute_time(
    tmp_path, monkeypatch
) -> None:
    agent = _agent(tmp_path)
    schedule = _schedule_from_params(
        agent,
        {"schedule_kind": "at", "after_seconds": 90, "timezone": "UTC"},
        now=1_784_423_093,
    )
    assert schedule == {
        "kind": "at",
        "at": "2026-07-19T01:06:23Z",
        "timezone": "UTC",
    }

    monkeypatch.setattr(
        "agent_py_agent.agent.scheduler.tool.time.time", lambda: 1_784_423_093
    )
    created = ScheduleTool(agent).execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "90 秒后提醒",
            "prompt": "提醒用户检查备份",
            "schedule_kind": "at",
            "after_seconds": 90,
            "timezone": "UTC",
            "__tool_call_id": "relative-90-seconds",
        }
    )
    assert created.ok is True
    assert _payload(created)["job"]["schedule"] == schedule

    for bad in (
        {"schedule_kind": "at", "at": "2026-07-19T01:10:00Z", "after_seconds": 90},
        {"schedule_kind": "every", "after_seconds": 90},
        {"schedule_kind": "at", "after_seconds": "90"},
        {"schedule_kind": "at", "at": 1_784_423_200},
    ):
        result = ScheduleTool(agent).execute(
            {"action": "create", "description": "合成监控说明", "name": "bad", "prompt": "bad", **bad}
        )
        assert result.ok is False
        assert result.error_code == "SCHEDULER_INVALID_SCHEDULE"


def test_schedule_create_refuses_to_guess_thread_or_skill(tmp_path) -> None:
    no_thread = ScheduleTool(_agent(tmp_path, with_thread=False)).execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "提醒",
            "prompt": "提醒我",
            "schedule_kind": "every",
            "every_seconds": 600,
        }
    )
    assert no_thread.ok is False
    assert no_thread.error_code == "SCHEDULER_THREAD_REQUIRED"

    missing_skill = ScheduleTool(_agent(tmp_path)).execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "提醒",
            "prompt": "提醒我",
            "schedule_kind": "every",
            "every_seconds": 600,
            "skill_ids": ["private:missing"],
        }
    )
    assert missing_skill.ok is False
    assert missing_skill.error_code == "SCHEDULER_SKILL_NOT_AVAILABLE"

    invalid_grace = ScheduleTool(_agent(tmp_path)).execute(
        {
            "action": "create", "description": "合成监控说明",
            "name": "提醒",
            "prompt": "提醒我",
            "schedule_kind": "every",
            "every_seconds": 600,
            "misfire_grace_seconds": "not-an-integer",
        }
    )
    assert invalid_grace.ok is False
    assert invalid_grace.error_code == "SCHEDULER_INVALID_SCHEDULE"


def test_deleting_again_without_a_version_returns_the_deleted_monitor(tmp_path) -> None:
    tool = ScheduleTool(agent := _agent(tmp_path))
    job = _payload(tool.execute({"action": "create", "description": "合成监控说明", "name": "gone", "prompt": "test",
                                 "schedule_kind": "every", "every_seconds": 600}))["job"]
    # 宿主（/schedule）带版本号删掉的监控，模型再删一次不带版本号：原样返回已删除，不报版本冲突。
    stored_version = agent.scheduler_repository.get_job(job["job_id"])["version"]
    agent.scheduler_repository.delete_job(job["job_id"], expected_version=stored_version)
    again = tool.execute({"action": "delete", "job_id": job["job_id"]})
    assert again.ok, again.output


@pytest.mark.parametrize(("provider", "kind", "owner_id"), [
    ("local", "main", "main"),
    ("feishu", "user", "user-1"),
])
def test_manual_run_receipts_explain_queued_and_active_rounds(tmp_path, provider, kind, owner_id):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    agent = _agent(tmp_path, provider=provider, kind=kind, owner_id=owner_id)
    tool = ScheduleTool(agent)
    created = tool.execute({
        "action": "create", "description": "合成监控说明", "name": "服务巡检", "prompt": "检查服务",
        "schedule_kind": "every", "every_seconds": 600,
    })
    assert created.ok, created.output
    job_id = _payload(created)["job"]["job_id"]
    args = {"action": "run_now", "job_id": job_id}
    accepted = tool.execute(args)
    assert accepted.ok, accepted.output
    receipt = _payload(accepted)
    assert receipt["run"]["status"] == "queued" and not receipt["run"]["started_at"]
    assert receipt["message"] == "已预约一轮，等待调度，尚未开始。用 execution 查看当前轮。"

    refused = tool.execute(args)
    assert refused.error_code == "SCHEDULER_CONFLICT" and refused.effect_outcome == "not_started"
    assert _payload(refused)["error"] == "此监控已有未结束的轮次，未预约新一轮。"
    assert refused.next_action == "用 execution 查看当前轮。可以等它结束；确需中止时，用 cancel，并确认停止后再预约。"
    assert "version" not in error_contract(refused.error_code).recovery_hint
    current = _payload(tool.execute({"action": "get", "job_id": job_id}))["job"]["current_run"]
    assert current["run_id"] == receipt["run"]["run_id"] and current["status"] == "queued"


def test_schedule_mutations_need_no_version_and_run_now_is_durable(tmp_path) -> None:
    agent = _agent(tmp_path)
    tool = ScheduleTool(agent)
    job = _payload(
        tool.execute(
            {
                "action": "create", "description": "合成监控说明",
                "name": "test",
                "prompt": "test now",
                "schedule_kind": "every",
                "every_seconds": 600,
            }
        )
    )["job"]
    # 12-11：监控不用传版本号（每轮运行都会推进版本，模型拿到的总是过期的），宿主按当前内容改。
    for action in ("pause", "resume"):
        changed = tool.execute({"action": action, "job_id": job["job_id"]})
        assert changed.ok, changed.output

    run = _payload(tool.execute({"action": "run_now", "job_id": job["job_id"]}))["run"]
    assert run["status"] == "queued"
    assert run["run_id"].startswith("srun_")

    fetched = _payload(tool.execute({"action": "get", "job_id": job["job_id"]}))
    assert fetched["job"]["current_run"]["run_id"] == run["run_id"]
    assert fetched["job"]["current_run"]["status"] == "queued"
    listed = _payload(tool.execute({"action": "list"}))
    assert listed["jobs"][0]["current_run"]["run_id"] == run["run_id"]
    assert listed["load_error_codes"] == []

    claimed = agent.scheduler_repository.claim_run(
        run["run_id"],
        lease_seconds=300,
        now=100.0,
    )
    assert claimed is not None
    agent.scheduler_repository.mark_run_running(
        run["run_id"],
        claimed["claim_id"],
        now=101.0,
    )
    agent.scheduler_repository.park_run_waiting(
        run["run_id"],
        claimed["claim_id"],
        now=102.0,
    )
    waiting = _payload(tool.execute({"action": "get", "job_id": job["job_id"]}))
    assert waiting["job"]["current_run"]["status"] == "waiting"
    assert waiting["job"]["current_run"]["waiting_since"]


def test_schedule_stale_version_is_not_started_instead_of_unknown(tmp_path) -> None:
    """CAS 冲突发生在写入前，必须允许模型读取新 version 后安全换参重试。"""
    from agent_py_agent.agent.tooling.tool_operation_coordinator import (
        _operation_status_for_result,
    )

    agent = _agent(tmp_path)
    tool = ScheduleTool(agent)
    created = _payload(
        tool.execute(
            {
                "action": "create", "description": "合成监控说明",
                "name": "stale-version",
                "prompt": "验证冲突",
                "schedule_kind": "every",
                "every_seconds": 600,
            }
        )
    )["job"]
    created_version = agent.scheduler_repository.get_job(created["job_id"])["version"]
    paused = _payload(
        tool.execute(
            {
                "action": "pause",
                "job_id": created["job_id"],
                "expected_version": created_version,
            }
        )
    )["job"]

    conflict = tool.execute(
        {
            "action": "delete",
            "job_id": created["job_id"],
            "expected_version": created_version,
        }
    )

    assert conflict.ok is False
    assert conflict.error_code == "SCHEDULER_CONFLICT"
    assert conflict.effect_outcome == "not_started"
    assert _operation_status_for_result(conflict) == "failed"
    current = _payload(tool.execute({"action": "get", "job_id": created["job_id"]}))["job"]
    assert current["status"] == "paused"
    assert current["definition_generation"] == paused["definition_generation"]
