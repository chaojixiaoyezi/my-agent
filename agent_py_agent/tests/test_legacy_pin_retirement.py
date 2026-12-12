"""旧版本的固定引用不参与当前执行，保留原记录供回退读取。"""
import json

import pytest

from agent_py_agent.agent.scheduler.execution_policy import normalize_execution_target


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_synthetic"])
def home(tmp_path, request):
    return tmp_path / "owners" / request.param


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path.read_bytes()


def test_legacy_scheduler_target(home):
    from agent_py_agent.agent.assets.monitor_adapter import list_monitor_descriptors

    store = home / "data/scheduler/store.json"
    target = {"kind": "script", "asset_id": "collect", "pinned_version": 1}
    before = _save(store, {"jobs": {"job": {"job_id": "job", "status": "paused", "execution_target": target}}})
    assert list_monitor_descriptors(home)[0]["refs"] == [{"kind": "script", "id": "collect"}]
    loaded = normalize_execution_target(json.loads(store.read_bytes())["jobs"]["job"]["execution_target"])
    assert loaded["asset_id"] == "collect" and "pinned_version" not in loaded
    assert store.read_bytes() == before


def test_monitor_binding_read_only(home):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor
    from agent_py_agent.agent.gateway_parts.plugin_broker_api import dispatch_plugin_broker_request

    path = home / "data/monitors/watch.json"
    before = _save(path, {"id": "watch", "kind": "monitor", "refs": {"scripts": ["collect"]},
                          "metadata": {"pinned_version": 3, "upgrade_policy": "pinned", "appended_steps": [],
                                       "base_target": {"kind": "script", "asset_id": "collect"},
                                       "execution_target": {"kind": "script", "asset_id": "old"}}})
    assert get_monitor_descriptor(home, "watch")["refs"] == [{"kind": "script", "id": "collect"}]
    for action in ("assets.bind", "assets.save"):
        result = dispatch_plugin_broker_request(home, owner_id=home.as_posix().split("/owners/")[1],
            action=action, payload={"kind": "monitor", "id": "watch"})
        assert result["error_code"] == "MONITOR_BINDING_RETIRED" and result["effect_outcome"] == "not_started"
        assert "pre_script" in result["error_message"]
    assert path.read_bytes() == before


def test_thread_discovery_does_not_mount_assets(home):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.loop_support import _initial_loop_loaded_tool_names
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation.tool_discovery import active_tools_for_compact

    store = ConversationStore(home / "workspace/conversations")
    thread = store.threads.create()
    names = ["workflows", "scripts"]
    old = store.threads.create()
    metadata = {**old.metadata, "pinned_tool_names": names, "discovered_tool_history": names,
                "asset_mount_evaluated": True}
    store.threads.update_atomic(old.thread_id, lambda row: replace(row, metadata=metadata))
    assert active_tools_for_compact(store.threads.require(old.thread_id),
                                    admissible_pending=frozenset({"scripts"})) == ("scripts",)
    assert store.threads.require(old.thread_id).metadata == metadata
    params = SimpleNamespace(source="gateway", context_scope="default", allowed_tools=None,
                             task_attributes={"conversation_thread_id": thread.thread_id}, user_prompt="固定查询")
    seed = SimpleNamespace(effective_contract_snapshot=None, tool_runtime_snapshot=None)
    agent = SimpleNamespace(conversation_store=store)
    assert not _initial_loop_loaded_tool_names(agent, params, seed, SimpleNamespace(loaded_tool_names=()))
    assert store.threads.require(thread.thread_id).metadata == thread.metadata


def test_old_trial_cannot_roll_back_current_code(home):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    root = home / "data/asset_evolution"
    trial = root / "trials/collect.json"
    before = _save(trial, {"schema_version": "asset_evolution_trial.v1", "asset_id": "collect",
                           "promoted_version": 2, "promoted_definition_ref": "a" * 64,
                           "promoted_sha256": "b" * 64, "base_version": 1, "active": True})
    original = _save(root / "requests/old.json", {"schema_version": "asset_evolution_request.v1", "run_id": "old",
          "executions": [{"asset_id": "collect", "execution": {"sha256": "b" * 64, "call_id": "c"}}]})
    scripts = ScriptStore(home)
    scripts.save_script(AssetDescriptor("collect", "script", "采集"), "print(3)")
    assert scripts.get_script("collect")["code"].strip() == "print(3)"
    assert (root / "requests/old.json").read_bytes() == original
    assert trial.read_bytes() == before


def test_live_script_ignores_publications_and_leaves_them_intact(home):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.assets.workspace_assets import commit_asset_batch
    from agent_py_agent.agent.workflows.script_runner import ScriptRunner
    from agent_py_agent.tests.legacy_asset_records import legacy_versions

    root = home / "data/asset_evolution"
    local = home.name == "main"
    legacy_versions(home, "script", "collect", 564 if local else 15)
    if local:
        legacy_versions(home, "workflow", "flow", 504)
        assert (root / "versions/workflow/flow/v504.json").is_file()
    for folder, schema in (("pending", "asset_publication"), ("compat", "asset_compat"), ("drafts", "asset_draft")):
        _save(root / folder / "script/collect.json", {"schema_version": schema + ".v1",
              "kind": "script", "asset_id": "collect", "phase": "prepared", "snapshot": {}, "edges": []})

    def snapshot():
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    before = snapshot()
    store = ScriptStore(home)
    desc = AssetDescriptor("collect", "script", "合成查询")
    store.save_script(desc, 'print(1)')
    commit_asset_batch([{"kind": "script", "id": desc.id, "descriptor": desc.to_dict(),
                         "expected_revision": 1, "code": 'print(\'{"current": true}\')'}], owner_home=home)
    result = ScriptRunner(home, use_sandbox=False, restrict_to_roots=True).run_script(desc.id)
    assert result.ok and result.output_data == {"current": True}
    assert store.delete_script(desc.id)
    assert snapshot() == before


def test_compacted_thread_cannot_revive_legacy_tools(home):
    from dataclasses import replace

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation.tool_discovery import active_tools_for_compact

    store = ConversationStore(home / "workspace/conversations")
    thread = store.threads.create()
    metadata = {**thread.metadata, "discovered_tool_history": ["workflows", "scripts"],
                "pinned_tool_names": ["workflows"], "pending_discovered_tools": ["scripts"]}
    store.threads.update_atomic(thread.thread_id, lambda row: replace(row, compact_generation=1, metadata=metadata))
    saved = store.threads.require(thread.thread_id)
    assert active_tools_for_compact(saved, max_active_discovered=1) == ("scripts",)
    assert store.threads.require(thread.thread_id).metadata == metadata


def test_disabled_evolution_request_stays_out_of_skill_fifo(home):
    from agent_py_agent.agent.capability.skill_learning_store import (
        REQUEST_SCHEMA_VERSION,
        SkillLearningStore,
    )

    store = SkillLearningStore(home / "learning", home / "skills")
    old = store.requests_dir / "1700000000000-1111111111111111.json"
    live = store.requests_dir / "1700000000001-2222222222222222.json"
    base = {"schema_version": REQUEST_SCHEMA_VERSION, "attempts": 0}
    original = _save(old, {**base, "request_key": "1" * 16, "asset_evolution_run_id": "old",
                           "asset_evolution_only": True})
    _save(live, {**base, "request_key": "2" * 16})
    assert store.pending_requests(refill=True, include_overflow=True) == [live]
    assert store.read_request(live)["request_key"] == "2" * 16
    assert old.read_bytes() == original


def test_retired_gc_cursors_cannot_delete_evolution_files(home):
    from datetime import datetime, timezone

    from agent_py_agent.agent.assets.revision_history import maintain_asset_auxiliary_lane
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        ensure_owner_home,
        home_paths_with_owner,
    )
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        validate_lane_receipt,
    )

    paths = ensure_my_agent_home(home / "test")
    if home.name != "main":
        identity = OwnerIdentity.provider_user("feishu", home.name)
        paths = home_paths_with_owner(paths, ensure_owner_home(paths.root, identity))
    root = paths.owner_home_dir / "data/asset_evolution"
    files = {
        "requests/old.json": {"schema_version": "asset_evolution_request.v1", "run_id": "old", "result": {"status": "done"}},
        "drafts/script/old.json": {"schema_version": "asset_draft.v1", "asset_id": "old", "kind": "script"},
        "candidates/script/old/old.json": {"schema_version": "asset_evolution_candidate.v1", "candidate_id": "old"},
    }
    original = {root / name: _save(root / name, {**data, "created_at": "2020-01-01T00:00:00Z"})
                for name, data in files.items()}
    for phase in ("requests", "drafts", "candidates"):
        cursor = {"phase": phase, "kind": "script", "after": ""}
        # 首片可能仅够加载维护依赖，按实际回执续扫，不能因旧游标重入历史目录。
        for _ in range(3):
            request = StorageLaneRequest("asset_auxiliary", paths, datetime.now(timezone.utc).timestamp(), cursor,
                                         StorageLaneBudget(128, None, None), False, False, None, None)
            result = validate_lane_receipt(maintain_asset_auxiliary_lane(request))
            assert result["items"] == result["bytes"] == result["deleted_items"] == 0
            assert not result["errors"]
            if result["complete"]:
                break
            cursor = result["cursor"]
            assert cursor["phase"] == "extractions"
        else:
            pytest.fail("旧维护游标没有退出")
    assert all(path.read_bytes() == body for path, body in original.items())


def test_learned_registry_ignores_legacy_priority(home):
    from agent_py_agent.agent.capability.skill_learning_maintenance import (
        control_learning,
        recommended_learning,
    )
    from agent_py_agent.agent.capability.skill_learning_store import (
        LearnedSkill,
        SkillLearningRegistry,
        SkillLearningStore,
    )

    store = SkillLearningStore(home / "learning", home / "skills")
    stamp = "2026-12-11T00:00:00Z"
    records = {}
    for index in range(307):
        name = f"skill-{index:03}"
        records[name] = LearnedSkill(name, 1, "a" * 64, stamp, stamp,
                                     maintenance={"state": "trial", "pinned": index == 306})
    original = _save(store.registry_path, SkillLearningRegistry(skills=records).to_record())
    registry = store.load_registry()
    assert len(registry.skills) == 307 and registry.skills["skill-306"].maintenance["pinned"]
    assert recommended_learning(registry, 1) == {"skill-000"}
    for action in ("pin", "unpin"):
        with pytest.raises(ValueError, match="正式 Skill"):
            control_learning(store, "skill-306", operation=action)
    assert store.registry_path.read_bytes() == original


def test_retired_learned_actions_have_a_redirect(home):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_command

    for action in ("pin", "unpin"):
        command = parse_conversation_command(f"/skills learned {action} skill-306")
        assert not command.valid and "正式 Skill" in command.usage
    assert parse_conversation_command("/skills learned restore skill-306").valid


def test_orphan_binding_is_disabled(home):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor

    path = home / "data/monitors/orphan.json"
    legacy = {"pinned_version": 1, "upgrade_policy": "pinned", "composition": {}, "appended_steps": [],
              "execution_target": {"kind": "script", "asset_id": "old"}, "version_projection": "script:old"}
    before = _save(path, {"id": "orphan", "metadata": {"alias": "旧监控", **legacy},
                          "schedule_spec": {"kind": "every", "every_seconds": 300, "enabled": True}})
    orphan = get_monitor_descriptor(home, "orphan")
    assert not orphan["enabled"] and not orphan["schedule_spec"]["enabled"]
    active = get_monitor_descriptor(home, "orphan", {"job_id": "orphan", "status": "active",
                                    "schedule": {"kind": "every", "every_seconds": 600}})
    assert active["enabled"] and active["schedule_spec"]["enabled"]
    for item in (orphan, active):
        assert item["metadata"]["alias"] == "旧监控"
        assert not legacy.keys() & item["metadata"].keys()
    assert path.read_bytes() == before


def test_historical_schedule_round_trip(home):
    from agent_py_agent.agent.scheduler.repository import _updated_job, parse_scheduler_job

    local = home.name == "main"
    owner = {"provider": "local" if local else "feishu", "kind": "user", "id": home.name}
    job = {"schema_version": "scheduler_job.v1", "job_id": "job_old", "thread_id": "old",
           "owner": owner, "version": 1, "name": "巡检", "prompt": "汇总", "status": "paused",
           "schedule": {"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}}
    target = {"kind": "script", "asset_id": "collect"}
    ref = {"schema_version": "scheduler_execution_definition.v1", **target, "definition_sha256": "0" * 64}
    jobs = {f"job_{i}": {**job, "job_id": f"job_{i}",
                         "status": "deleted" if local and 7 <= i < 68 else "paused",
                         "execution_target": {**target, "execution_definition_ref": ref} if i < 68 else None}
            for i in range(315 if local else 30)}
    path = home / "data/scheduler/store.json"
    before = _save(path, {"owner": owner, "jobs": jobs})
    for raw in json.loads(path.read_bytes())["jobs"].values():
        assert parse_scheduler_job(raw, owner)[1] == ""
    for saved_target in ({**target, "pinned_version": 1}, target):
        saved, error = parse_scheduler_job({**job, "execution_target": saved_target}, owner)
        assert not error
        updated = _updated_job(saved, {"name": "重命名"}, now=901)
        assert parse_scheduler_job(updated, owner)[1] == ""
        assert updated["execution_target"] == saved_target
    assert path.read_bytes() == before


def test_reopen_thread_inventory(home):
    from dataclasses import replace

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation.tool_discovery import active_tools_for_compact

    root = home / "workspace/conversations"
    threads = ConversationStore(root).threads
    sample = threads.create()
    records = {}
    local = home.name == "main"
    # 198 个工作流、59 个脚本，52 个重合。飞书另取无旧字段的对照组。
    for index in range(250 if local else 17):
        names = (["workflows"] if index < 198 else []) + (["scripts"] if 146 <= index < 205 else [])
        metadata = dict(sample.metadata)
        if local and names:
            metadata.update(pinned_tool_names=names, asset_mount_evaluated=True, discovered_tool_history=names)
        identifier = sample.thread_id if not index else f"thread_{index:032x}"
        threads.write(replace(sample, thread_id=identifier, compact_generation=1, metadata=metadata))
        path = threads.storage.thread_path(identifier)
        records[identifier] = path, path.read_bytes()
    reopened = ConversationStore(root).threads
    for identifier, (path, original) in records.items():
        assert active_tools_for_compact(reopened.require(identifier)) == ()
        assert path.read_bytes() == original


def test_script_version_redirect(home):
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

    tool = ScriptsTool(home)
    for key in ("version", "pinned_version", "expected_script_pin"):
        result = tool.execute({"action": "run", "script_id": "collect", "inputs": {}, key: 1})
        assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS"
        assert result.effect_outcome == "not_started" and 'scripts(action="view")' in result.next_action


def test_retired_workflow_draft_cannot_be_overwritten(home):
    from types import SimpleNamespace

    from agent_py_agent.agent.plugin_host.asset_graph_v2_handlers import _save as save_asset
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    root = home / "data/asset_evolution"
    path = root / "drafts/workflow/flow.json"
    before = _save(path, {"schema_version": "asset_draft.v1", "kind": "workflow", "asset_id": "flow",
                          "created_at": "2026-12-11T00:00:00Z", "payload_blob": "a" * 64})
    request = SimpleNamespace(home=home, owner_id=home.name, payload={"kind": "workflow", "id": "flow",
                              "definition": {"descriptor": {"name": "历史草稿"}, "steps": []}, "draft": True})
    with pytest.raises(HostAPIError) as error:
        save_asset(request)
    assert error.value.outcome == "not_started" and "固定脚本" in error.value.message
    assert path.read_bytes() == before and not (root / "blobs").exists()


def test_draft_candidates_stay_dormant(home):
    import time
    from types import SimpleNamespace

    from agent_py_agent.agent.assets import asset_candidates as candidates

    home.mkdir(parents=True, exist_ok=True)
    paths = SimpleNamespace(owner_home_dir=home, owner_id=home.name)
    with candidates._writer(home) as conn:
        for kind in ("workflow", "script"):
            conn.execute("INSERT INTO asset_candidates VALUES(?,?,?,?,'pending',1,1,?)",
                         (kind, kind, "job_old", kind, json.dumps({"evidence": {"sequence": []}})))
    old = candidates._row(home, "workflow")
    assert [item["kind"] for item in candidates.list_candidates(home)["items"]] == ["script"]
    for operation in (candidates.approve_candidate, candidates.reject_candidate):
        with pytest.raises(candidates.AssetCandidateError, match="固定脚本"):
            operation(paths, "workflow", actor="agent")
    with candidates._writer(home) as conn:
        conn.execute("UPDATE asset_candidates SET status='rejected' WHERE kind='script'")
    counts = {"promoted": 0, "blocked": 0}
    candidates._auto_promote(paths, counts, now=time.time(), deadline=time.monotonic() + 5, limit=16, workspace_root=None)
    assert counts == {"promoted": 0, "blocked": 0} and candidates._row(home, "workflow") == old
    assert not (home / "data/asset_evolution").exists()


def test_pending_review_does_not_reopen_archived_code(home):
    import hashlib
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.orchestration.tools.requirement_review_material import (
        workflow_review_material,
    )
    from agent_py_agent.agent.workflows.native_governance import review_binding

    raw = b"print('old script')"
    digest = hashlib.sha256(raw).hexdigest()
    path = home / "data/asset_evolution/blobs" / digest[:2] / digest
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    spec = {"step_id": "review", "mode": "deterministic_script", "script_id": "collect", "name": "审核"}
    snapshot = {"descriptor": {"id": "flow", "kind": "workflow", "name": "旧流程",
                               "metadata": {"workflow_review_policy": {"steps": ["review"]}}},
                "steps": [spec], "_frozen_scripts": {"review": {"script_id": "collect", "code_sha256": digest}}}
    step = SimpleNamespace(**spec, status="failed", error_code="WORKFLOW_REVIEW_REQUIRED", input_snapshot={},
                           escalation_result={"attempt_id": "first", "effect_started": False})
    run = SimpleNamespace(owner_id=home.name, workflow_run_id="pending", scope_snapshot={}, business_context={},
                          status="paused_for_resume", steps=[step], execution_definition_ref="a" * 64)
    binding = review_binding(run, step, snapshot)
    step.escalation_result["pending_review"] = binding
    requirement = SimpleNamespace(root=str(home), task_id=run.workflow_run_id, owner_ref=run.owner_id,
                                  requirement_id=binding["requirement_id"], input_version=binding["input_version"])
    material = workflow_review_material(home, run, requirement, snapshot)
    assert material["coverage"] == "partial" and "code" not in material["script"]
    assert material["script"]["reason_code"] == "SCRIPT_HISTORY_RETIRED"
    assert path.read_bytes() == raw


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_legacy_batch_respects_only_commit_decision(home, committed):
    from agent_py_agent.agent.assets import asset_root_lock
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    assets = home / "scripts/collect"
    store = ScriptStore(home)
    store.save_script(AssetDescriptor("collect", "script", "历史采集"), "print(7)\n")
    updates = {key: (assets / key).read_text() for key in ("script.json", "main.py")}
    entries = [{"parts": ["scripts", "collect", key], "previous": None, "stage": f".{key}.stage-" + "0" * 32}
               for key in updates]
    obligation = {"kind": "script", "id": "collect", "payload": json.loads(updates["script.json"]),
                  "previous": dict.fromkeys(updates), "updates": updates}
    journal = home / ".asset-batch.json"
    _save(journal, {"schema_version": "asset_batch.v1", "entries": entries, "committed": committed,
                    "asset_history": [obligation]})
    history = home / "data/asset_evolution"
    requests = {history / f"requests/run_{index}.json": {"schema_version": "asset_evolution_request.v1",
                "run_id": f"run_{index}", "executions": []} for index in range(313 if home.name == "main" else 0)}
    before = {path: _save(path, data) for path, data in requests.items()}
    with asset_root_lock(home):
        assert not journal.exists()
    if committed:
        assert ScriptStore(home).get_script("collect")["code"].strip() == "print(7)"
    else:
        assert all(not (assets / name).exists() for name in updates)
    assert not (history / "versions/script/collect.json").exists()
    assert all(path.read_bytes() == data for path, data in before.items())
