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
    from agent_py_agent.agent.assets.revision_history import peek_latest_version
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.assets.workspace_assets import commit_asset_batch
    from agent_py_agent.agent.workflows.script_runner import ScriptRunner
    from agent_py_agent.tests.legacy_asset_records import legacy_versions

    root = home / "data/asset_evolution"
    local = home.name == "main"
    legacy_versions(home, "script", "collect", 564 if local else 15)
    if local:
        legacy_versions(home, "workflow", "flow", 504)
        assert peek_latest_version(home, "workflow", "flow")["version"] == 504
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
