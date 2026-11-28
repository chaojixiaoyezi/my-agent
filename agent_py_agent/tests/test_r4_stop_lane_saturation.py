"""满载业务池和阻塞一般恢复都不能替原 runner 交退出证明或拖住独立 stop 车道。"""
from pathlib import Path
from threading import Event, current_thread

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_r3_stop_runner_proofs import _hold_pending_write, _queued_child
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _settled,
    _stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import _limit_physical_pool


@pytest.mark.parametrize('route', ['/client/turn-stop', '/control', '/ask'])
def test_original_runner_ends_on_stop_lane_while_business_and_recovery_are_blocked(gateway, monkeypatch, route):
    agent, paths, server = gateway
    _limit_physical_pool(monkeypatch)
    context = GatewayRunContext(agent, paths, Path(agent.home_paths.root) / 'config.yaml')
    binding = getattr(context, 'stop_lane_binding', None)
    if binding is not None:
        binding.set_result(server.server._lanes)
    dispatcher = gateway_loops._RequestDispatcher(context, paths)
    business, recovery, release, settled = Event(), Event(), Event(), Event()
    def post():
        if route == '/client/turn-stop':
            return _stop(gateway, 'busy-stop')
        body = {'metadata': {'message_id': 'busy-stop'}, 'command' if route == '/control' else 'goal': '/stop'}
        return _request(gateway, 'POST', route, body)
    frozen_and_delivered = Event()
    writers = []
    write = operations._stop_receipt_write

    def observe_write(paths, receipt):
        value = write(paths, receipt)
        manifest = receipt.stop_manifest or {}
        if (receipt.client_message_id == 'busy-stop' and manifest.get('pending_runner_freeze')
                and (manifest.get('acted') or {}).get('requests') == ['request']
                and not (paths.inbox / 'request.json').exists()
                and (paths.terminal / 'request.json').is_file()
                and read_json_file(paths.terminal / 'request.json').get('terminal_response', {}).get('status') == 'cancelled'):
            frozen_and_delivered.set()
        if receipt.state == 'completed' and receipt.command_kind == 'stop':
            writers.append(current_thread().name)
            settled.set()
        return value

    def hold_business():
        assert current_thread().name.startswith('gw-exec')
        business.set()
        assert release.wait(30)

    def hold_recovery():
        recovery.set()
        assert release.wait(30)
        return None

    monkeypatch.setattr(operations, '_stop_receipt_write', observe_write)
    monkeypatch.setattr(dispatcher, '_drain_deferred_closeouts', hold_recovery)
    busy = dispatcher._executor.submit(hold_business)
    lanes = dispatcher.maintenance_lanes
    try:
        lanes.start()
        assert business.wait(5) and recovery.wait(5) and dispatcher._executor._max_workers == 1
        _, child = _queued_child(gateway)
        manager = agent.subagents
        attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
        with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
            with _hold_pending_write(manager, child, monkeypatch):
                code, reply = post()
                assert code == 202 and reply['control_state'] in {'prepared', 'executing', 'stop_convergence_pending'}, reply
                operation_id = reply['operation_id']
                path = _receipt_path(gateway, operation_id)
                assert operation_id and read_json_file(path)['operation_id'] == operation_id
                assert frozen_and_delivered.wait(5), '原排队请求尚未实际取消，或未留下待采的 runner 快照'
                stored = read_json_file(path)
                assert stored['client_message_id'] == 'busy-stop' and stored['operation_id'] == operation_id
                assert stored['stop_manifest']['pending_runner_freeze']
                assert stored['stop_manifest']['acted']['requests'] == ['request']
                assert _settled(gateway, paths.inbox / 'request.json') and not settled.is_set()
        assert settled.wait(8), '原停止回执仍被一般恢复或业务执行阻塞'
        assert not release.is_set() and not busy.done()
        assert writers and all(name.startswith('gateway-http-stop') for name in writers)
        receipt = read_json_file(path)
        assert ['request', child.id, attempt, session['session_id']] in receipt['stop_manifest']['runner_refs']
        assert receipt['result']['details']['convergence']['proofs'] == _ALL_PROVEN
        status, replay = _request(gateway, 'GET', f'/control-status/{operation_id}')
        assert status == 200 and replay['control_state'] == 'completed'
        again, same = post()
        assert again == 200 and same['operation_id'] == operation_id
        assert len(writers) == 1
    finally:
        release.set()
        lanes.stop(5)
        busy.result(5)
        dispatcher.shutdown()
