import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.revision_history import blob_put
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.asset_evolution_routes import (
    read_evolution_json,
    write_evolution_json,
)
from agent_py_agent.agent.capability.skill_learning import SkillLearningService
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
from agent_py_agent.tests.test_skill_learning import _ctx, _runtime
from agent_py_agent.tests.test_v15_w7_evolution_routes import verified_target


@pytest.mark.parametrize('mode', ['restricted', 'disabled', 'missing-host'])
def test_background_run_pending(tmp_path, mode):
    fixture = _runtime(tmp_path)
    owner = fixture.home.owner_home_dir
    paths = home_paths_with_owner(fixture.home, resolve_owner_home(fixture.home.root))
    permissions = json.loads(paths.owner_permissions_json.read_text())
    permissions['network']['enabled'] = mode != 'disabled'
    paths.owner_permissions_json.write_text(json.dumps(permissions))
    policy = replace(resolve_effective_owner_policy(paths), network_egress=NetworkEgressPolicy(mode='public_only'))
    host = None if mode == 'missing-host' else SimpleNamespace(home_paths=paths, owner_policy=policy)
    service = SkillLearningService(fixture.store, fixture.service.settings,
                                  replace(fixture.service.runtime, task_completion_host=host))
    code = 'def main(inputs):\n return {"result": "04:27"}\n'
    blob_put(owner, code.encode())

    def enqueue(run_id, thread):
        target = verified_target(code, literals=['04:27'])
        request = {'schema_version': 'asset_evolution_request.v1', 'run_id': run_id, 'thread_id': thread,
                   'created_at': datetime.now(timezone.utc).isoformat(), 'targets': [target], 'evidence_tags': []}
        address = ('data', 'asset_evolution', 'requests', run_id + '.json')
        write_evolution_json(owner, address, request)
        ctx = _ctx(run_id, tool_runtime_evidence={'asset_evolution_run_id': run_id})
        assert service.enqueue_from_finalize(ctx) == 'queued'
        return address

    first = enqueue('first', 'thread-first')
    second = enqueue('second', 'thread-second')
    first_run = service.run_pending(expected_request_path=fixture.store.pending_requests()[0])
    first_row = read_evolution_json(owner, first)['result']['routes'][0]
    second_run = service.run_pending(expected_request_path=fixture.store.pending_requests()[0])
    second_row = read_evolution_json(owner, second)['result']['routes'][0]
    assert first_run.status == second_run.status == 'skipped'
    assert fixture.backend.prompts == [] and not fixture.store.pending_requests()
    if mode == 'restricted':
        assert first_row['status'] == 'draft' and second_row['status'] == 'promoted'
        assert ScriptStore(owner).get_script(second_row['asset_id']) is not None
    else:
        reason = 'NETWORK_DISABLED' if mode == 'disabled' else 'OWNER_PERMISSIONS_UNAVAILABLE'
        for row in (first_row, second_row):
            assert row['status'] == 'skipped'
            assert row['effect_outcome'] == 'not_started'
            assert row['error_code'] == reason and row['next_action']
        assert not ScriptStore(owner).list_scripts()


@pytest.mark.parametrize('source', ['sandbox', 'gate'])
@pytest.mark.parametrize('outcome', ['not_started', 'unknown', 'failed'])
def test_reused_draft_refusal_preserves_exact_effect_outcome(tmp_path, monkeypatch, source, outcome):
    from agent_py_agent.agent.assets import turn_extractor
    from agent_py_agent.agent.attempt.sandbox import SandboxUnavailableError
    from agent_py_agent.agent.capability import asset_promotion
    from agent_py_agent.agent.capability.asset_evolution import AssetEvolutionService
    from agent_py_agent.agent.capability.skill_learning_publish import SkillLearningGateError

    draft = {'status': 'draft', 'proposal_id': 'draft-example', 'asset_id': 'example'}
    spec = {'script_id': 'example', 'entry_source': 'print("{}")',
            'descriptor': {'summary': 'example', 'io_contract': {}}}
    monkeypatch.setattr(turn_extractor, 'get_extraction_proposal', lambda *_: {'candidate_scripts': [spec]})
    if source == 'gate':
        refusal = SkillLearningGateError('NETWORK_DISABLED', {'effect_outcome': outcome})
    else:
        refusal = SandboxUnavailableError('sandbox refusal')
        refusal.inner_code = 'NETWORK_DISABLED'
        refusal.effect_outcome = outcome

    def refuse(*args, **kwargs):
        raise refusal

    monkeypatch.setattr(asset_promotion, '_promote_script_asset', refuse)
    service = AssetEvolutionService(tmp_path)
    if outcome == 'not_started':
        row = service._promote_reused_draft(draft)
        assert row == {**draft, 'effect_outcome': outcome, 'reason': 'NETWORK_DISABLED',
                       'error_code': 'NETWORK_DISABLED', 'next_action': row['next_action']}
        assert row['next_action']
    else:
        with pytest.raises(type(refusal)) as caught:
            service._promote_reused_draft(draft)
        assert caught.value is refusal
    assert ScriptStore(tmp_path).get_script('example') is None
