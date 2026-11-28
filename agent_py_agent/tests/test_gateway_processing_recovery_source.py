"""单进程只回收自己的过期请求，保留仍带旧执行来源的原始记录。"""
import time
from dataclasses import asdict

import pytest

from agent_py_agent.agent.gateway_parts.io import (
    read_json_file,
    write_gateway_request,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import (
    _RecoveryContext,
    recover_gateway_processing_requests_report,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@pytest.mark.parametrize('marker', ['ordinary', 'owner_only', 'full_route', 'partial_route', 'null_route', 'binding_only'])
def test_processing_recovery_keeps_old_source_and_accepts_ordinary_owner(tmp_path, monkeypatch, marker):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    ensure_gateway_folders(paths)
    if marker == 'owner_only':
        request_id = 'gwreq-bound'
        queued = write_gateway_request(paths, {
            'id': request_id, 'kind': 'ask', 'prompt': '恢复同一请求', 'save': False,
            'metadata': {REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main())},
        })
    else:
        request_id, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='恢复同一请求', save=False))
    claim = claim_request(paths, queued)
    payload = read_json_file(claim.path)
    if marker == 'full_route':
        payload['route'] = {'c_run_id': 'old', 'worker': 0}
    elif marker == 'partial_route':
        payload['route'] = {'c_run_id': 'old'}
    elif marker == 'null_route':
        payload['route'] = None
    elif marker == 'binding_only':
        payload['metadata']['gateway_admin_binding_version'] = 1
    write_json_file_atomic(claim.path, payload)
    before = claim.path.read_bytes()

    def unexpected_runtime_db(*args, **kwargs):
        pytest.fail('文件队列恢复不能额外探查旧执行者的 RuntimeDB')

    monkeypatch.setattr(RuntimeRepository, '__init__', unexpected_runtime_db)
    context = _RecoveryContext(time.time() + 100, 3, 1, False, None, None)
    report = recover_gateway_processing_requests_report(paths, params=context)
    assert report.summary['checked'] == 1 and report.summary['failed'] == 0
    if marker in {'ordinary', 'owner_only'}:
        assert report.summary['requeued'] == 1 and report.load_errors == []
        assert not claim.path.exists()
        restored = read_json_file(queued)
        assert restored['id'] == request_id and restored['status'] == 'pending'
        if marker == 'owner_only':
            assert restored['metadata'][REQUEST_OWNER_KEY] == asdict(OwnerIdentity.local_main())
            assert restored['request_fingerprint'] == payload['request_fingerprint']
    else:
        [error] = report.load_errors
        assert error['error_code'] == 'GATEWAY_REVERSE_MIGRATION_UNSUPPORTED'
        assert error['effect_outcome'] == 'not_started'
        assert report.summary['requeued'] == 0 and claim.path.read_bytes() == before
        assert not queued.exists() and not (paths.terminal / queued.name).exists()
