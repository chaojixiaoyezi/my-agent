"""Minimal monitor tool (`schedule`) contracts for a Feishu user owner."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.package_snapshot import (
    CapabilityFile,
    CapabilityPackageSnapshot,
)
from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshot, SkillSnapshotEntry
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.scheduler import tool as sched_tool_mod
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.scheduler.tool import ScheduleTool, build_schedule_tool_model_spec
from agent_py_agent.agent.tooling.input_schema import validate_tool_input


def _feishu_agent(tmp_path: Path):
    return _agent_for_owner(tmp_path, "feishu", "user", "ou_synth_1")


def _agent_for_owner(tmp_path: Path, provider: str, kind: str, owner_id: str):
    owner_home = tmp_path / "owner"
    owner_home.mkdir(parents=True, exist_ok=True)
    store = ConversationStore(owner_home / "data" / "conversation")
    thread = store.threads.get_or_create(
        {
            "owner_id": owner_id,
            "canonical_user_id": owner_id,
            "channel": provider,
            "channel_conversation_id": "oc_synth_1",
            "channel_user_id": owner_id,
        }
    )
    repository = SchedulerRepository(
        owner_home / "data" / "scheduler",
        owner_provider=provider,
        owner_kind=kind,
        owner_id=owner_id,
        default_timezone="Asia/Shanghai",
    )
    home_paths = SimpleNamespace(
        root=tmp_path,
        owner_home_dir=owner_home,
        owner_provider=provider,
        owner_kind=kind,
        owner_id=owner_id,
    )
    actor = HostChannelActor(
        owner_id=owner_id,
        source_thread_id=thread.thread_id,
        entry_request_id="req-feishu-1",
        channel=provider,
        conversation_id="oc_synth_1",
        actor_id=owner_id,
    ) if provider == "feishu" else None
    agent = SimpleNamespace(
        home_paths=home_paths,
        scheduler_repository=repository,
        config=SimpleNamespace(timezone="Asia/Shanghai"),
        _current_run_params=RunParams(
            request_id="req-feishu-1",
            task_id="task-feishu-1",
            host_channel_actor=actor,
            task_attributes={
                "conversation_thread_id": thread.thread_id,
                "conversation_task_id": "task-feishu-1",
            },
        ),
        conversation_store=store,
    )
    return agent, owner_home, repository, store, thread.thread_id


def _save_owner_script(owner_home: Path, script_id: str) -> None:
    ScriptStore(owner_home).save_script(
        AssetDescriptor(
            id=script_id,
            kind="script",
            name="合成前置检查",
            summary="检查待办是否有更新，没有变化时不输出任何内容。",
            owner_id="ou_synth_1",
        ),
        "print('changed')\n",
    )


def _payload(outcome) -> dict[str, object]:
    return json.loads(outcome.output)


@pytest.mark.parametrize(("provider", "kind", "owner_id"), [
    ("local", "main", "main"),
    ("feishu", "user", "ou_synth_1"),
])
def test_pre_script_history_preserves_prestart_refusal(tmp_path, provider, kind, owner_id):
    agent, owner_home, repo, _store, _thread_id = _agent_for_owner(tmp_path, provider, kind, owner_id)
    _save_owner_script(owner_home, "check_inbox")
    tool = ScheduleTool(agent)
    created = tool.execute({
        "action": "create", "name": "收件箱监控", "description": "拉取收件箱变化",
        "prompt": "整理新的待办", "schedule_kind": "every", "every_seconds": 300,
        "pre_script": "check_inbox",
    })
    assert created.ok, created.output
    job_id = _payload(created)["job"]["job_id"]
    run = repo.reserve_manual_run(job_id)
    run_id = run["run_id"]
    claim = repo.claim_run(run_id, lease_seconds=300, now=run["dispatch_after"] + 1)
    assert claim is not None
    claim_id = claim["claim_id"]
    reason = "缺少系统的可用凭据，脚本未启动。请让用户通过安全卡提供凭据。"
    observation = {"status": "failed", "started": False, "exit_code": None,
                   "error_code": "CREDENTIAL_NOT_FOUND", "error_message": reason,
                   "stdout": "private-stdout", "stderr_tail": "private-stderr"}
    repo.record_pre_script(run_id, claim_id, observation)
    repo.finish_run(run_id, claim_id, SchedulerRunFinish(
        status="cancelled", error_code="SCHEDULED_TASK_CANCELLED",
    ))

    result = tool.execute({"action": "history", "job_id": job_id})
    projected, = _payload(result)["runs"]
    assert projected["error_code"] == "SCHEDULED_TASK_CANCELLED"
    expected = {key: observation[key] for key in ("status", "started", "exit_code", "error_code")}
    assert projected["pre_script_observation"] == {**expected, "error_message": reason}
    assert "private-" not in result.output

    metadata = tool.execute({"action": "history", "job_id": job_id, "metadata_only": True})
    projected, = _payload(metadata)["runs"]
    assert projected["pre_script_observation"] == expected
    assert reason not in metadata.output and "private-" not in metadata.output


@pytest.mark.parametrize(("provider", "kind", "owner_id"), [
    ("local", "main", "main"),
    ("feishu", "user", "ou_synth_1"),
])
def test_monitor_update_warning_points_to_supported_script_binding(tmp_path, provider, kind, owner_id):
    agent, owner_home, _repo, _store, _thread_id = _agent_for_owner(tmp_path, provider, kind, owner_id)
    _save_owner_script(owner_home, "check_inbox")
    _save_owner_script(owner_home, "check_orders")
    tool = ScheduleTool(agent)
    created = tool.execute({
        "action": "create", "name": "收件箱监控", "description": "用 check_inbox 检查收件箱",
        "prompt": "整理新的待办", "schedule_kind": "every", "every_seconds": 300,
        "pre_script": "check_inbox",
    })
    assert created.ok, created.output
    assert not _payload(created).get("warnings")
    updated = tool.execute({
        "action": "update", "job_id": _payload(created)["job"]["job_id"],
        "description": "用 check_inbox 检查待办", "pre_script": "check_orders",
    })
    assert updated.ok, updated.output
    warning, = _payload(updated)["warnings"]
    assert warning["code"] == "DESCRIPTION_REF_MISSING" and warning["id"] == "check_inbox"
    assert "pre_script" in warning["detail"] and "uses" not in warning["detail"]


def test_update_changes_only_the_settings_that_were_named(tmp_path):
    """只说“连败 3 次就停”，以前定的每轮时限、失败后调查和固定模型都要留着。"""
    agent, _home, repo, _store, _thread_id = _agent_for_owner(tmp_path, "feishu", "user", "ou_synth_1")
    tool = ScheduleTool(agent)
    created = tool.execute({
        "action": "create", "name": "日报", "description": "每天整理", "prompt": "整理", "schedule_kind": "every",
        "every_seconds": 600, "policy": {"run_timeout_seconds": 900, "on_failure": {"investigate": True, "after_failures": 3}},
    })
    assert created.ok, created.output
    job_id = _payload(created)["job"]["job_id"]
    for change in ({"failure_pause_after": 3}, {"on_failure": {"retry_once": True}}):
        updated = tool.execute({"action": "update", "job_id": job_id, "description": "每天整理", "policy": change})
        assert updated.ok, updated.output
    saved = repo.get_job(job_id)["policy"]
    assert (saved["run_timeout_seconds"], saved["failure_pause_after"]) == (900, 3)
    assert saved["on_failure"] == {"investigate": True, "after_failures": 3, "retry_once": True, "prompt": ""}

    fixed = {"mode": "followup", "model_policy": "fixed", "profile_id": "fast"}
    assert sched_tool_mod._kept_settings(fixed, {"mode": "isolated"}) == {**fixed, "mode": "isolated"}
    assert sched_tool_mod._kept_settings(fixed, {"model_policy": "inherit"}) == {"mode": "followup", "model_policy": "inherit"}


def test_create_and_update_pre_script_existing_and_missing(tmp_path: Path) -> None:
    agent, owner_home, repository, _store, _thread_id = _feishu_agent(tmp_path)
    _save_owner_script(owner_home, "check_inbox")
    _save_owner_script(owner_home, "check_orders")
    tool = ScheduleTool(agent)

    missing = tool.execute(
        {
            "action": "create",
            "name": "收件箱监控",
            "description": "每 5 分钟先运行固定脚本检查收件箱变化，有输出时通知我。",
            "prompt": "根据脚本输出整理新邮件摘要。",
            "schedule_kind": "every",
            "every_seconds": 300,
            "pre_script": "no_such_script",
        }
    )
    assert not missing.ok
    assert _payload(missing)["error"] == "没有名为 no_such_script 的固定脚本，请先用 scripts save 保存。"

    created = tool.execute(
        {
            "action": "create",
            "name": "收件箱监控",
            "description": "每 5 分钟先运行 check_inbox，有变化时总结通知。",
            "prompt": "根据前置脚本输出整理新邮件摘要。",
            "schedule_kind": "every",
            "every_seconds": 300,
            "pre_script": "check_inbox",
            "pre_script_inputs": {"folder": "inbox", "limit": 20},
        }
    )
    assert created.ok, created.output
    created_job = _payload(created)["job"]
    job_id = str(created_job["job_id"])
    assert created_job["pre_script"] == "check_inbox"
    assert created_job["pre_script_inputs"] == {"folder": "inbox", "limit": 20}
    assert "version" not in created_job
    assert created_job["definition_generation"] == 1

    stored = repository.get_job(job_id)
    assert stored["pre_script"] == "check_inbox"
    assert stored["pre_script_inputs"] == {"folder": "inbox", "limit": 20}

    listed = _payload(tool.execute({"action": "list"}))["jobs"]
    assert len(listed) == 1
    assert listed[0]["job_id"] == job_id
    assert listed[0]["pre_script_enabled"] is True
    assert "pre_script" not in listed[0]
    assert "pre_script_inputs" not in listed[0]
    assert "version" not in listed[0]
    assert listed[0]["definition_generation"] == 1

    fetched = _payload(tool.execute({"action": "get", "job_id": listed[0]["job_id"]}))["job"]
    assert fetched["pre_script"] == "check_inbox"
    assert fetched["pre_script_inputs"] == {"folder": "inbox", "limit": 20}
    assert "version" not in fetched
    assert fetched["definition_generation"] == 1

    bad_update = tool.execute(
        {
            "action": "update",
            "job_id": job_id,
            "description": "改用不存在的脚本。",
            "pre_script": "ghost_script",
        }
    )
    assert not bad_update.ok
    assert _payload(bad_update)["error"] == "没有名为 ghost_script 的固定脚本，请先用 scripts save 保存。"

    updated = tool.execute(
        {
            "action": "update",
            "job_id": job_id,
            "description": "改为每 5 分钟运行 check_orders 检查订单异常。",
            "pre_script": "check_orders",
            "pre_script_inputs": {"region": "east"},
        }
    )
    assert updated.ok, updated.output
    assert _payload(updated)["job"]["pre_script"] == "check_orders"
    assert _payload(updated)["job"]["pre_script_inputs"] == {"region": "east"}
    stored_after = repository.get_job(job_id)
    assert stored_after["pre_script"] == "check_orders"
    assert stored_after["pre_script_inputs"] == {"region": "east"}

    cleared = tool.execute(
        {
            "action": "update",
            "job_id": job_id,
            "description": "取消前置脚本，直接由模型检查。",
            "pre_script": "",
        }
    )
    assert cleared.ok, cleared.output
    assert _payload(cleared)["job"]["pre_script"] is None
    assert _payload(cleared)["job"]["pre_script_inputs"] is None
    [listed_after_clear] = _payload(tool.execute({"action": "list"}))["jobs"]
    assert listed_after_clear["job_id"] == job_id
    assert listed_after_clear["pre_script_enabled"] is False


def test_rules_create_and_update_are_refused_with_exact_message(tmp_path: Path) -> None:
    agent, _owner_home, _repository, _store, _thread_id = _feishu_agent(tmp_path)
    tool = ScheduleTool(agent)
    expected_msg = "子规则已停用，不能新建或修改；请改成 pre_script + 一段话"

    create_refused = tool.execute(
        {
            "action": "create",
            "name": "旧规则尝试",
            "description": "尝试建多规则监控。",
            "rules": [
                {
                    "id": "r1",
                    "name": "检查",
                    "use_llm": True,
                    "prompt": "检查状态",
                    "schedule": {"kind": "every", "every_seconds": 300, "anchor_at": 1000},
                }
            ],
        }
    )
    assert not create_refused.ok
    assert _payload(create_refused)["error"] == expected_msg

    created = tool.execute(
        {
            "action": "create",
            "name": "普通监控",
            "description": "每 5 分钟检查一次服务状态。",
            "prompt": "检查服务状态并汇报异常。",
            "schedule_kind": "every",
            "every_seconds": 300,
        }
    )
    assert created.ok, created.output
    job_id = str(_payload(created)["job"]["job_id"])

    update_refused = tool.execute(
        {
            "action": "update",
            "job_id": job_id,
            "description": "尝试追加规则。",
            "rules": [
                {
                    "id": "r1",
                    "name": "检查",
                    "use_llm": True,
                    "prompt": "检查状态",
                    "schedule": {"kind": "every", "every_seconds": 300, "anchor_at": 1000},
                }
            ],
        }
    )
    assert not update_refused.ok
    assert _payload(update_refused)["error"] == expected_msg


def test_legacy_rules_job_still_loads_and_lists_readonly_with_note(tmp_path: Path) -> None:
    agent, _owner_home, repository, _store, thread_id = _feishu_agent(tmp_path)
    expected_note = "子规则已停用，不能新建或修改；请改成 pre_script + 一段话"

    legacy_job, _deduped = repository.create_job(
        SchedulerJobCreateRequest(
            name="存量多规则监控",
            prompt="",
            thread_id=thread_id,
            schedule={"kind": "every", "every_seconds": 300, "anchor_at": 1000},
            now=1000.0,
            creator={"channel": "feishu", "actor_id": "ou_synth_1"},
            rules=[
                {
                    "id": "morning",
                    "name": "早巡",
                    "use_llm": True,
                    "prompt": "汇总晨间告警",
                    "schedule": {"kind": "every", "every_seconds": 300, "anchor_at": 1000},
                }
            ],
        )
    )
    reloaded = SchedulerRepository(
        repository.root,
        owner_provider="feishu",
        owner_kind="user",
        owner_id="ou_synth_1",
        default_timezone="Asia/Shanghai",
    )
    agent.scheduler_repository = reloaded
    assert reloaded.get_job(str(legacy_job["job_id"]))["rules"][0]["id"] == "morning"

    tool = ScheduleTool(agent)
    listed = _payload(tool.execute({"action": "list"}))["jobs"]
    assert len(listed) == 1
    assert listed[0]["rules"][0]["id"] == "morning"
    assert listed[0]["rules_read_only"] is True
    assert listed[0]["rules_note"] == expected_note
    assert "version" not in listed[0]
    assert isinstance(listed[0]["definition_generation"], int)

    detail = _payload(tool.execute({"action": "get", "job_id": str(legacy_job["job_id"])}))["job"]
    assert detail["rules"][0]["id"] == "morning"
    assert detail["rules_read_only"] is True
    assert detail["rules_note"] == expected_note
    assert "version" not in detail
    assert isinstance(detail["definition_generation"], int)


def test_schedule_schema_size_and_removed_surface() -> None:
    spec = build_schedule_tool_model_spec()
    props = spec.input_schema["properties"]
    actions = set(props["action"]["enum"])

    for removed_param in (
        "rules",
        "precheck",
        "postcheck",
        "execution_target",
        "use_llm",
        "uses",
        "new_monitor_basis",
        "candidate",
        "parity",
        "switch_policy",
        "step_policies",
        "description_after_switch",
    ):
        assert removed_param not in props
    assert not any(action.startswith("shadow_") for action in actions)
    assert "pre_script" in props and "pre_script_inputs" in props
    assert "credential_targets" in props and "description" in props

    for example in spec.hints.examples:
        assert validate_tool_input(json.loads(example), spec.input_schema).ok, example

    compact = json.dumps(
        {"name": spec.name, "description": spec.description, "parameters": spec.input_schema},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    tokens = estimate_tokens(compact)
    assert tokens <= 2000, f"compact spec too large: {tokens} tokens"


def test_skills_resolve_live_by_name_never_failing_on_edit_or_delete(tmp_path: Path) -> None:
    _agent, _owner_home, repository, store, _thread_id = _feishu_agent(tmp_path)
    skill_entry = SkillSnapshotEntry(
        stable_id="owner:daily-brief",
        name="daily-brief",
        description="日报汇总",
        path="",
        source="owner",
        category="",
        content_sha256="1" * 64,
    )
    package = CapabilityPackageSnapshot(
        "pack-a",
        "1.0.0",
        "",
        "",
        (),
        "README.md",
        "2" * 64,
        "3" * 64,
        (CapabilityFile("README.md", "4" * 64),),
        lambda _path: b"synthetic",
    )
    current_snapshot = SkillSnapshot((skill_entry,), (), "", "ou_synth_1", "", (package,))
    service = SchedulerService(
        repository,
        conversation_store=store,
        skill_snapshot_provider=lambda _ids: current_snapshot,
    )

    old_refs = [
        {"stable_id": "owner:daily-brief", "name": "daily-brief", "content_sha256": "a" * 64},
        {**package.to_ref(), "activation_id": "f" * 64, "content_sha256": "e" * 64},
    ]
    resolved, error = service.resolve_skill_references({"skill_refs": old_refs})
    assert error == ""
    assert [row["stable_id"] for row in resolved] == ["owner:daily-brief", package.stable_id]
    assert resolved[0]["content_sha256"] == "1" * 64
    assert resolved[1]["activation_id"] == "3" * 64

    current_snapshot = replace(current_snapshot, entries=(), packages=())
    resolved_missing, error_missing = service.resolve_skill_references({"skill_refs": old_refs})
    assert error_missing == ""
    assert resolved_missing == []
