"""同一暂存目录的每次脚本启动均消费原 owner 的实时出站上界。"""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.asset_evolution_replay import replay_evolution_candidate
from agent_py_agent.agent.capability.asset_promotion import (
    _stage_dir,
    _staging_network_args,
    bind_promotion_host,
    promote_verified_asset,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.agent.workflows import script_runner


@pytest.mark.parametrize("explicit_snapshot", [True, False])
@pytest.mark.parametrize("update", ["disabled", "invalid", "narrow", "widen", "queued_disabled", "queued_narrow"])
def test_next_staged_spawn_rechecks_original_owner(tmp_path, monkeypatch, explicit_snapshot, update):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    permissions = json.loads(owner.permissions_json.read_text(encoding="utf-8"))

    def set_network(enabled=True, allow=()):
        permissions["network"] = {
            "enabled": enabled,
            "egress": {"mode": "allowlist", "allow": list(allow)},
        }
        owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")

    first_allow = ["one.example", "two.example"] if update in {"narrow", "queued_narrow"} else ["one.example"]
    set_network(allow=first_allow)
    records, starts = [], []
    plan_original = script_runner.plan_sandbox_egress
    execute_original = script_runner._execute

    def plan(record, *, network_access):
        records.append(record)
        return plan_original(record, network_access=network_access)

    def execute(command, cwd, env, data, timeout, capture):
        starts.append(command)
        capture["started"] = True
        return 0, '{"value": 1}', '', '', {}

    monkeypatch.setattr(script_runner, "plan_sandbox_egress", plan)
    monkeypatch.setattr(script_runner, "_execute", execute)
    monkeypatch.setattr(script_runner, "_can_apply_sandbox", lambda *args, **kwargs: True)
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, "build_argv", lambda self, args: args)
    with bind_promotion_host(host):
        args = _staging_network_args(owner.home_dir) if explicit_snapshot else {}
        with _stage_dir(owner.home_dir, network_egress=args.get("network_egress")) as stage:
            descriptor = AssetDescriptor("fixture", "script", "fixture")
            ScriptStore(stage).save_script(descriptor, 'print(\'{"value": 1}\')\n')
            runner = script_runner.ScriptRunner(stage, use_sandbox=True, restrict_to_roots=True, **args)
            assert runner.run_script("fixture").ok
            assert tuple(records[0]["allow"]) == tuple(first_allow)
            if update in {"queued_disabled", "queued_narrow"}:
                @contextmanager
                def slot(**kwargs):
                    set_network(enabled=update != "queued_disabled", allow=["one.example"])
                    yield SimpleNamespace(state="inactive")

                def unexpected_spawn(*args, **kwargs):
                    pytest.fail("权限在准入等待期间变化时不允许使用旧计划启动")

                monkeypatch.setattr(script_runner, "_execute", execute_original)
                monkeypatch.setattr(
                    script_runner, "global_subprocess_admission", lambda: SimpleNamespace(slot=slot),
                )
                monkeypatch.setattr(script_runner.subprocess, "Popen", unexpected_spawn)
                with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                    runner.run_script("fixture")
                assert caught.value.effect_outcome == "not_started"
                assert caught.value.inner_code == (
                    "NETWORK_DISABLED" if update == "queued_disabled" else "OWNER_PERMISSIONS_CHANGED"
                )
                assert len(starts) == 1
                return
            if update == "disabled":
                set_network(enabled=False)
            elif update == "invalid":
                owner.permissions_json.write_text("{", encoding="utf-8")
            else:
                set_network(allow=["one.example"] if update == "narrow" else ["one.example", "two.example"])

            if update in {"disabled", "invalid"}:
                with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                    runner.run_script("fixture")
                assert caught.value.effect_outcome == "not_started"
                assert caught.value.inner_code == (
                    "NETWORK_DISABLED" if update == "disabled" else "OWNER_PERMISSIONS_INVALID"
                )
                assert len(starts) == len(records) == 1
            else:
                assert runner.run_script("fixture").ok
                assert len(starts) == len(records) == 2
                assert tuple(records[1]["allow"]) == ("one.example",)
                assert records[1]["owner_id"] == owner.owner_id


@pytest.mark.parametrize("entry", ["replay", "workflow"])
def test_staging_entry_stops_after_revocation_between_samples_or_steps(tmp_path, monkeypatch, entry):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    permissions = json.loads(owner.permissions_json.read_text(encoding="utf-8"))
    descriptor = AssetDescriptor("collect", "script", "collect", io_contract={"outputs": ["rows"]})
    code = 'print(\'{"rows": 3}\')\n'
    launches = []

    def execute(command, _cwd, _env, _data, _timeout, capture):
        launches.append(command)
        capture["started"] = True
        permissions["network"]["enabled"] = False
        owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")
        return 0, '{"rows": 3}', '', '', {}

    monkeypatch.setattr(script_runner, "_execute", execute)
    monkeypatch.setattr(script_runner, "_can_apply_sandbox", lambda *args, **kwargs: True)
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, "build_argv", lambda self, args: args)
    with bind_promotion_host(host):
        if entry == "replay":
            result = replay_evolution_candidate(
                owner.home_dir, "collect", code, descriptor,
                samples=[
                    SimpleNamespace(input_snapshot={"sample": number}, output_snapshot={"rows": 3})
                    for number in range(2)
                ],
            )
            assert result["verdict"] == "inconclusive"
            assert result["effect_outcome"] == "not_started"
            assert result["replayed"] == 1
        else:
            ScriptStore(owner.home_dir).save_script(descriptor, code)
            result = promote_verified_asset(owner.home_dir, {
                "kind": "workflow", "name": "sample", "description": "离线多步验证",
                "steps": [
                    {"step_id": step, "name": step, "mode": "deterministic_script", "script_id": "collect"}
                    for step in ("one", "two")
                ],
                "io_contract": {"outputs": ["rows"]},
            })
            assert result is None
    assert len(launches) == 1
