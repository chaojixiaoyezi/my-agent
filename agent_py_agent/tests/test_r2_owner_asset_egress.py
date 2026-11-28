"""真实晋升/回放控制流共用原 owner 网络策略。"""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.asset_evolution_replay import replay_evolution_candidate
from agent_py_agent.agent.capability.asset_promotion import (
    bind_promotion_host,
    promote_verified_asset,
)
from agent_py_agent.agent.capability.skill_learning_publish import SkillLearningGateError
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.agent.workflows import script_runner


@pytest.mark.parametrize('entry', ['script', 'workflow', 'replay'])
@pytest.mark.parametrize('mode', ['disabled', 'invalid', 'restricted', 'open', 'inherited', 'unbound', 'unavailable'])
def test_staging_uses_original_owner_network(tmp_path, monkeypatch, entry, mode):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    ceiling = resolve_effective_owner_policy(paths)
    if mode == 'inherited':
        ceiling = replace(ceiling, network_egress=NetworkEgressPolicy(mode='public_only'))
    host = None if mode == 'unbound' else SimpleNamespace(home_paths=paths, owner_policy=ceiling)
    permissions = json.loads(owner.permissions_json.read_text())
    permissions['network'] = {
        'enabled': mode != 'disabled',
        'egress': {'mode': {'restricted': 'public_only', 'unavailable': 'public_only', 'invalid': 'invalid-mode'}.get(mode, 'open')},
    }
    owner.permissions_json.write_text(json.dumps(permissions), encoding='utf-8')
    script = AssetDescriptor('collect', 'script', 'collect', io_contract={'outputs': ['rows']})
    code = 'print(\'{"rows": 3}\')\n'
    calls = []

    def observe_launch(_command, _cwd, _env, _input, _timeout, capture):
        calls.append(capture['network_access'])
        capture['started'] = True
        return 0, '{"rows": 3}', '', '', {}

    plans = []
    specs = []
    original_plan = script_runner.plan_sandbox_egress

    def observe_plan(record, *, network_access):
        plans.append((record, network_access))
        return original_plan(record, network_access=network_access)

    def observe_sandbox(sandbox, command):
        specs.append(sandbox.spec)
        return command

    monkeypatch.setattr(script_runner, 'plan_sandbox_egress', observe_plan)
    monkeypatch.setattr(script_runner, '_execute', observe_launch)
    monkeypatch.setattr(script_runner, '_can_apply_sandbox', lambda *_args, **_kwargs: mode != 'unavailable')
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, 'build_argv', observe_sandbox)

    def run_entry():
        if entry == 'replay':
            return replay_evolution_candidate(owner.home_dir, 'collect', code, script, samples=[
                SimpleNamespace(input_snapshot={}, output_snapshot={'rows': 3}),
            ])
        if entry == 'script':
            candidate = {'code': code}
        else:
            ScriptStore(owner.home_dir).save_script(script, code)
            candidate = {'steps': [{'step_id': 'one', 'name': 'offline', 'mode': 'deterministic_script',
                                    'script_id': 'collect'}]}
        return promote_verified_asset(owner.home_dir, {
            **candidate, 'kind': entry, 'name': 'sample', 'description': '离线测试',
            'io_contract': {'outputs': ['rows']},
        })

    def execute():
        with bind_promotion_host(host):
            return run_entry()

    refused = {'disabled': 'NETWORK_DISABLED', 'invalid': 'OWNER_PERMISSIONS_INVALID',
               'unbound': 'OWNER_PERMISSIONS_UNAVAILABLE', 'unavailable': 'SANDBOX_UNAVAILABLE'}
    if mode in refused:
        if entry == 'replay':
            receipt = execute()
            assert receipt['verdict'] == 'inconclusive'
        else:
            with pytest.raises(SkillLearningGateError) as caught:
                execute()
            receipt = caught.value.detail
        assert receipt['effect_outcome'] == 'not_started'
        assert receipt['error_code'] == refused[mode]
        assert not calls
        assert bool(plans) == (mode == 'unavailable')
        assert not specs
    else:
        receipt = execute()
        assert receipt and (entry != 'replay' or receipt['verdict'] == 'passed')
        assert calls == [True]
        assert len(plans) == 1
        record, enabled = plans[0]
        assert enabled is True
        assert record['owner_id'] == owner.owner_id
        restricted = mode in {'restricted', 'inherited'}
        assert record['mode'] == ('public_only' if restricted else 'open')
        assert len(specs) == 1
        assert specs[0].network_access is True
        assert (specs[0].egress_route is not None) == restricted


@pytest.mark.parametrize('bound', [False, True], ids=['unbound', 'bound-restricted'])
def test_draft_equivalence_uses_bound_original_owner(tmp_path, monkeypatch, bound):
    from datetime import datetime, timezone

    from agent_py_agent.agent.assets.mutation_ledger import evolution_value_hash
    from agent_py_agent.agent.capability.asset_evolution_routes import route_new_script

    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    ceiling = replace(resolve_effective_owner_policy(paths), network_egress=NetworkEgressPolicy(mode='public_only'))
    host = SimpleNamespace(home_paths=paths, owner_policy=ceiling) if bound else None
    calls = []
    specs = []

    def observe_launch(*args):
        calls.append(args)
        return 0, '{"rows": 3}', '', '', {}

    def observe_sandbox(sandbox, command):
        specs.append(sandbox.spec)
        return command

    monkeypatch.setattr(script_runner, '_execute', observe_launch)
    monkeypatch.setattr(script_runner, '_can_apply_sandbox', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, 'build_argv', observe_sandbox)
    target = {
        'path': 'collect.py',
        'io_contract': {'outputs': ['rows']},
        'execution': {'input_hash': evolution_value_hash({}), 'output_hash': evolution_value_hash({'rows': 3})},
    }
    request = {'run_id': 'draft', 'thread_id': 'thread', 'created_at': datetime.now(timezone.utc).isoformat()}

    code = 'def main(inputs):\n    return {"rows": 3}\n'
    with bind_promotion_host(host):
        if bound:
            result = route_new_script(owner.home_dir, request, target, code, 'a' * 64)
            assert result['status'] == 'draft'
            assert len(calls) == len(specs) == 1
            assert specs[0].egress_route is not None
        else:
            with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                route_new_script(owner.home_dir, request, target, code, 'a' * 64)
            assert caught.value.inner_code == 'OWNER_PERMISSIONS_UNAVAILABLE'
            assert caught.value.effect_outcome == 'not_started'
            assert not calls and not specs
