"""真实单进程 Gateway 生命周期在停止或失败时保留创建者捕获的身份。"""
import json
import os
from argparse import Namespace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import supervisor
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_process as gateway
from agent_py_agent.cli.models import GatewayRunContext


@pytest.fixture
def terminal(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    args = Namespace(config=str(tmp_path / "agent.yaml"))
    run = gateway._gateway_run_context_from_args(gateway._GatewayRunBuildRequest(None, paths, args))
    assert run.process_identity["pid"] == os.getpid() and run.process_started_at > 0
    return SimpleNamespace(context=run, paths=paths)


def test_terminal_identity_recaptured_by_fresh_supervisor(terminal):
    gateway._record_gateway_service_termination(terminal.paths, None, os.getpid(),
        gateway._GatewayServiceTermination("stopped", "planned_stop", "test stop", "", 0), context=terminal.context)
    view = SimpleNamespace(_paths=terminal.paths)
    assert supervisor._standalone_state_identity_status(view) == (True, os.getpid(), terminal.context.process_identity)
    assert json.loads(terminal.paths.state.read_bytes())["started_at"] == terminal.context.process_started_at


@pytest.mark.parametrize('status,exit_code', [('stopped', 0), ('failed', 2)])
def test_terminal_identity_is_original_context_not_detail_or_old_state(terminal, status, exit_code):
    case = terminal
    details = {'process_identity': {'pid': 99999}, 'started_at': -1, 'other_detail': 'retained'}
    gateway._record_gateway_service_termination(case.paths, None, os.getpid(),
        gateway._GatewayServiceTermination(status, 'test_kind', '', '', exit_code, details), context=case.context)
    state = json.loads(case.paths.state.read_bytes())
    assert state['process_identity'] == case.context.process_identity
    assert state['started_at'] == case.context.process_started_at
    assert state['pid'] == os.getpid()
    assert state['other_detail'] == 'retained' and state['exit_code'] == exit_code
    assert ('error_code' in state) is (status == 'failed')
    assert details['process_identity'] == {'pid': 99999}, 'writer cannot mutate caller data'


@pytest.mark.parametrize('status,exit_code', [('stopped', 0), ('failed', 2)])
def test_terminal_projection_preserves_original_fields(tmp_path, monkeypatch, status, exit_code):
    paths = gateway_paths_from_root(tmp_path)
    identity = {'host_id': 'synthetic-host', 'pid': 1234, 'start_time': 'synthetic-birth'}
    context = GatewayRunContext(agent=None, paths=paths, config_path=tmp_path/'agent.yaml',
        process_identity=identity, process_started_at=100.0)
    events = []
    monkeypatch.setattr(gateway.time, 'time', lambda: 1234.0)
    monkeypatch.setattr(gateway, 'log_gateway_event', lambda agent, event, payload: events.append((event, dict(payload))))
    gateway._record_gateway_service_termination(paths, None, 1234,
        gateway._GatewayServiceTermination(status, 'test_kind', 'test_reason', 'test_summary', exit_code), context=context)
    expected = {'status': status, 'pid': 1234, 'stopped_at': 1234.0, 'termination_kind': 'test_kind',
        'termination_reason': 'test_reason', 'summary': 'test_summary', 'exit_code': exit_code,
        'process_identity': identity, 'started_at': 100.0}
    if status == 'failed':
        expected['error_code'] = 'GATEWAY_SERVICE_LOOP_UNEXPECTED_RETURN'
    assert json.loads(paths.state.read_bytes()) == expected
    assert events == [('gateway_run_failed' if status == 'failed' else 'gateway_run_stopped', expected)]
    assert not (paths.root/'workers/registry.json').exists()
