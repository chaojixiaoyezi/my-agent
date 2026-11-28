"""当前原执行者让出工作：单进程 claim 与文件 CAS，不启动服务/模型。"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import requeue_current_processing_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


def test_real_count0_frozen_owner_request_still_recovers(tmp_path):
    from agent_py_agent.agent.gateway_parts import (
        GatewayAskParams,
        gateway_paths,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.http_handlers import _prepare_http_gateway_input
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.recovery import (
        _RecoveryContext,
        recover_gateway_processing_requests_report,
    )
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.tests.test_local_store_gateway_recovery import (
        _ensure_gateway_dirs,
        _make_recovery_agent,
    )

    agent = _make_recovery_agent(tmp_path / 'project')
    agent.config.gateway_per_user_owner_scoping = False
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    rid, request_path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='合成恢复合同',save=False,agent=agent))
    payload = read_json_file(request_path)
    scope = GatewayControlScope('local-user', 'gateway-cli', 'default', resolved_owner=OwnerIdentity.local_main())
    prepared = _prepare_http_gateway_input(SimpleNamespace(agent=agent, paths=paths), scope, payload)
    assert REQUEST_OWNER_KEY in prepared
    assert 'route' not in prepared and 'gateway_admin_binding_version' not in prepared.get('metadata', {})
    write_json_file_atomic(request_path, prepared)
    claim = claim_request(paths, request_path)
    assert claim is not None
    before = claim.path.read_bytes()
    context = _RecoveryContext(time.time() + 100, 3, 1, False, agent, None)
    report = recover_gateway_processing_requests_report(paths, params=context)
    print({'summary':report.summary, 'load_errors':report.load_errors, 'processing_retained':claim.path.exists(), 'unchanged':claim.path.exists() and claim.path.read_bytes()==before})
    assert report.summary['requeued'] == 1, report.load_errors
    assert not report.load_errors
    pending=read_json_file(paths.inbox / claim.path.name)
    assert pending[REQUEST_OWNER_KEY] == prepared[REQUEST_OWNER_KEY]
    assert not claim.path.exists()


@pytest.mark.parametrize('source_state', ['present', 'missing', 'empty', 'null'])
def test_count0_repeated_recovery_preserves_immutable_source(tmp_path, source_state):
    from agent_py_agent.agent.gateway_parts import (
        GatewayAskParams,
        gateway_paths,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_request_fingerprint,
        read_json_file,
        write_json_file_atomic,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.recovery import (
        _RecoveryContext,
        recover_gateway_processing_requests_report,
    )
    from agent_py_agent.tests.test_local_store_gateway_recovery import (
        _ensure_gateway_dirs,
        _make_recovery_agent,
    )

    agent = _make_recovery_agent(tmp_path / 'count0')
    agent.config.gateway_per_user_owner_scoping = False
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    rid, pending, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='原输入来源恢复', save=False, agent=agent))
    original = read_json_file(pending)
    if source_state == 'missing':
        original.pop('source', None)
    else:
        original['source'] = {'present': 'synthetic-origin', 'empty': '', 'null': None}[source_state]
    original['request_fingerprint'] = gateway_request_fingerprint(original, rid)
    write_json_file_atomic(pending, original)
    expected = ('source' in original, original.get('source'), original['request_fingerprint'])
    for index in range(2):
        claim = claim_request(paths, pending)
        assert claim is not None
        report = recover_gateway_processing_requests_report(paths, params=_RecoveryContext(
            time.time()+100, 3, 1, False, agent, None,
        ))
        assert report.summary['requeued'] == 1 and not report.load_errors, (index, report)
        actual = read_json_file(pending)
        assert ('source' in actual, actual.get('source'), actual['request_fingerprint']) == expected




@pytest.fixture()
def current(tmp_path):
    from agent_py_agent.agent.gateway_parts.io import read_json_file
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import ensure_gateway_folders

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    _, pending, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="合成请求", save=False))
    claim = claim_request(paths, pending)
    assert claim is not None
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    agent = SimpleNamespace(home_paths=resolve_owner_home(tmp_path), conversation_store=SimpleNamespace())
    return claim, read_json_file(claim.path), agent, paths, transition


def test_current_yield_preserves_original_claim_identity(current):
    claim, original, agent, paths, transition = current
    when = time.time() + 60
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    assert requeue_current_processing_request(paths, claim, transition, not_before_at=when) is True
    pending = json.loads((paths.inbox / claim.path.name).read_bytes())
    assert not claim.path.exists()
    assert pending['id'] == original['id']
    assert pending['request_fingerprint'] == original['request_fingerprint']
    assert pending['status'] == 'pending' and pending['not_before_at'] == when
    assert 'execution_attempt_id' not in pending and 'lease_owner' not in pending
    assert not (paths.terminal / claim.path.name).exists()


@pytest.mark.parametrize('drift', ['attempt', 'epoch', 'owner', 'pending', 'terminal'])
def test_current_yield_drift_never_changes_original_source(current, drift):
    claim, original, agent, paths, transition = current
    if drift == 'attempt':
        original['execution_attempt_id'] = 'later-attempt'
    elif drift == 'epoch':
        original['lease_epoch'] += 1
    elif drift == 'owner':
        original['lease_owner'] = 'later-lease'
    else:
        target = paths.inbox if drift == 'pending' else paths.terminal
        (target / claim.path.name).write_text('{"id":"another-record"}')
    if drift in {'attempt','epoch','owner'}:
        claim.path.write_text(json.dumps(original))
    before = claim.path.read_bytes()
    with pytest.raises((DataCorruptionError, InterruptedError)):
        transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
        requeue_current_processing_request(paths, claim, transition, not_before_at=time.time()+60)
    assert claim.path.read_bytes() == before


@pytest.mark.parametrize('when', [False, float('nan'), float('inf'), -1])
def test_current_yield_rejects_invalid_deadline(current, when):
    claim, _, agent, paths, transition = current
    before = claim.path.read_bytes()
    with pytest.raises(DataCorruptionError):
        transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
        requeue_current_processing_request(paths, claim, transition, not_before_at=when)
    assert claim.path.read_bytes() == before


def test_current_yield_wrong_transition_never_acts(current):
    claim, _, agent, paths, transition = current
    before = claim.path.read_bytes()
    with pytest.raises(DataCorruptionError):
        transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
        wrong = replace(transition, execution_attempt_id="not-original")
        requeue_current_processing_request(paths, claim, wrong, not_before_at=time.time()+60)
    assert claim.path.read_bytes() == before


@pytest.mark.parametrize('stale', [False, True])
def test_history_preparation_uses_original_worker_lease_and_preserves_priority(current, stale):
    from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _ClaimedGatewayRequestContext,
        _requeue_history_preparation,
    )

    claim, original, agent, paths, _ = current
    agent.conversation_store = SimpleNamespace()
    context = _ClaimedGatewayRequestContext(agent, claim.path, dict(original), claim.request_id,
                                           claim.lease_owner)
    pending = GatewayHistoryPreparationPending(original, 'thread-test',
        {'cursor_before': 0, 'cursor_after': 500, 'source_end': 1200, 'reset_removed': 0})
    if stale:
        pending.execution_attempt_id = 'later-attempt'
    before = claim.path.read_bytes()
    if stale:
        with pytest.raises(DataCorruptionError):
            _requeue_history_preparation(context, paths, pending)
        assert claim.path.read_bytes() == before
    else:
        assert _requeue_history_preparation(context, paths, pending)
        result = json.loads((paths.inbox / claim.path.name).read_text())
        assert result.get('priority') == original.get('priority')
        assert result.get('requeued_at') == original.get('requeued_at')
        assert result['deferred_reason'] == 'GATEWAY_HISTORY_INDEX_PENDING'
        assert result['request_fingerprint'] == original['request_fingerprint']


def test_history_deferral_persists_budget_and_preserves_original_worker_identity(current):
    claim, original, agent, paths, _ = current
    started = time.time()
    when = started + 5
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    assert requeue_current_processing_request(
        paths, claim, transition, not_before_at=when, preserve_priority=True,
        deferred_reason="GATEWAY_HISTORY_INDEX_PENDING", history_retry_limit=16,
    )
    pending = json.loads((paths.inbox / claim.path.name).read_bytes())
    assert pending["history_preparation_retry_count"] == 1
    assert started <= pending["history_preparation_first_deferred_at"] <= when
    assert pending["request_fingerprint"] == original["request_fingerprint"]
    assert pending["id"] == original["id"] and pending["kind"] == original["kind"]
    assert not (paths.terminal / claim.path.name).exists()


@pytest.mark.parametrize("count,age", [(16, 1), (6, 31)])
def test_history_deferral_reuses_persisted_limit_after_worker_reconstruction(current, count, age):
    claim, original, agent, paths, _ = current
    persisted = dict(original, history_preparation_retry_count=count,
                     history_preparation_first_deferred_at=time.time() - age)
    claim.path.write_text(json.dumps(persisted), encoding="utf-8")
    before = claim.path.read_bytes()
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    assert not requeue_current_processing_request(
        paths, claim, transition, not_before_at=time.time() + 1, preserve_priority=True,
        deferred_reason="GATEWAY_HISTORY_INDEX_PENDING", history_retry_limit=16,
    )
    assert claim.path.read_bytes() == before
    assert not (paths.inbox / claim.path.name).exists()
    assert not (paths.terminal / claim.path.name).exists()
