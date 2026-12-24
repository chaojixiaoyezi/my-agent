"""原 HTTP Future只运输实际收尾异常链，不因permission清理完成推断canonical核收。"""
import errno
import json
import os
import time
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.tests._kept_view import kept_bytes, kept_exists, kept_glob
from agent_py_agent.tests.test_approval_retirement_lifecycle import (
    _drive_followup_until,
    _foreground,
    approval,
    install_original_approval_loop,
)


# LLM: 只建真实临时HTTP/Dispatcher/Agent.run与原ask，不替权限或结果；finally回收本测试原Thread/锁。
# 函数用途: 让测试在原handler之后制造收尾故障并观察同一个实际Future。
@contextmanager
def http_case(tmp_path, monkeypatch, lock_kind):
    from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.cli.gateway_loops import _RequestDispatcher
    from agent_py_agent.cli.models import GatewayRunContext

    world = _foreground(tmp_path, kind='user')
    agent, repo = world.agent, world.agent.subagents.runtime_db
    old = repo.get_attempt(world.params.attempt_id)
    repo.settle_agent_run(agent_run_id=old['agent_run_id'], attempt_id=world.params.attempt_id,
                         expected_attempt_status='running', status='cancelled')
    world.store.claims.finish({'thread_id': world.thread.thread_id, 'claim_id': world.claim['claim_id'], 'status': 'finished'})
    del agent._current_run_params
    ensure_gateway_folders(world.paths)
    seen = {'retain_lock': True}
    tool = install_original_approval_loop(world, monkeypatch, lock_kind, seen)
    server = GatewayHTTPServer(0, world.paths, params=GatewayHTTPServerParams(agent=agent))
    dispatcher = _RequestDispatcher(GatewayRunContext(agent, world.paths, tmp_path / 'synthetic.yaml'), world.paths)
    server.start()

    def ask(message):
        headers = {'Content-Type': 'application/json', **GatewayClientCredentials(agent.home_paths.root).headers(),
                   'X-User-Id': 'ou_synthetic', 'X-Channel': 'feishu', 'X-Conversation-Id': 'oc_private_synthetic'}
        body = {'goal': '合成普通需求', 'user_id': 'ou_synthetic', 'channel': 'feishu',
                'conversation_id': 'oc_private_synthetic', 'metadata': {'message_id': message}}
        request = urllib.request.Request('http://127.0.0.1:%s/ask' % server.server.server_address[1],
            data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(request) as response:
            assert response.status == 202
            return json.loads(response.read())

    def submit(message):
        submitted = ask(message)
        if 'first_request' not in seen:
            seen['first_request'] = submitted['request_id']
        while (claimed := dispatcher.tick()) == 0:
            time.sleep(.01)
        assert claimed == 1
        while True:
            rows = tuple(dispatcher._request_futures)
            if rows and rows[-1].done():
                return rows[-1], submitted
            time.sleep(.01)

    try:
        yield world, seen, tool, dispatcher, submit
    finally:
        if 'held_lock' in seen:
            seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._scan_gate.claims.drain()
        dispatcher._ready_executor.shutdown(wait=True)
        dispatcher._executor.shutdown(wait=True)
        server.stop()


# LLM: 故障只在当前原收尾入口抛同outer；不模拟scope、重写terminal或制造批准许可。
# 函数用途: 对比finish、严格接收、handler后审计与finally失败，确认自然context和既有cause均保留。
@pytest.mark.parametrize('phase', ['closeout', 'accept', 'audit', 'lease'])
@pytest.mark.parametrize('lock_kind', ['permission', 'json'])
def test_http_post_receive_outer_keeps_cause_and_unaccepted_future(tmp_path, monkeypatch, phase, lock_kind):
    with http_case(tmp_path, monkeypatch, lock_kind) as (world, seen, tool, dispatcher, submit):
        cause = LookupError('synthetic existing cause')
        outer = OSError(errno.EIO, 'synthetic original finalizer failure')
        outer.__cause__ = cause
        if phase == 'closeout':
            from agent_py_agent.agent.gateway_parts import terminal_closeout_intent

            def fail(paths, path, record):
                assert paths is world.paths or paths.root == world.paths.root
                assert record['request_id'] == seen['first_request']
                raise outer

            def fail_kept(paths, request_id, attempt_id, record):
                assert paths is world.paths or paths.root == world.paths.root
                assert record['request_id'] == seen['first_request']
                raise outer

            monkeypatch.setattr(terminal_closeout_intent, '_publish_once', fail)
            monkeypatch.setattr(terminal_closeout_intent, '_publish_once_kept', fail_kept)
        elif phase == 'accept':
            def fail(*args):
                raise outer

            monkeypatch.setattr(approval, 'accept_approval_retirement_terminal', fail)
        else:
            from agent_py_agent.agent.gateway_parts import request_execution
            name = '_complete_gateway_request_audit' if phase == 'audit' else '_stop_gateway_request_lease'
            original = getattr(request_execution, name)

            def fail(*args, **kwargs):
                result = original(*args, **kwargs)
                if 'error' in seen:
                    raise outer
                return result

            monkeypatch.setattr(request_execution, name, fail)
        future, submitted = submit('post-receive-' + phase)
        native = seen['error']
        observation = native._retirement_origin.observation
        observed = future.exception()
        if phase == 'closeout':
            assert isinstance(observed, request_worker._TerminalCloseoutIntentUnavailable)
            assert observed.__cause__ is outer
            assert not kept_exists(world.paths.terminal / (submitted['request_id'] + '.json'))
        else:
            assert observed is outer
        assert outer.__cause__ is cause
        assert approval.find_approval_retirement_error(observed) is native
        assert observation.pending_error is native and observation.terminal_acceptance is None
        assert native._retirement_origin.callback_closed and tool.calls == 0
        assert seen['handle'].path.exists()
        paths = [world.paths.terminal / (submitted['request_id'] + '.json'),
                 world.paths.processing / (submitted['request_id'] + '.json')]
        before = {str(path): kept_bytes(path) if kept_exists(path) else None for path in paths}
        request_worker.terminalize_unhandled_claimed_gateway_request(world.paths, paths[1], observed, agent=world.agent)
        assert before == {str(path): kept_bytes(path) if kept_exists(path) else None for path in paths}
        dispatcher._collect_request_futures()
        assert future in dispatcher._request_futures
        seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._collect_request_futures()
        assert future in dispatcher._request_futures and future.exception() is observed
        assert approval.retry_approval_retirement(native).status != 'unconfirmed'
        assert not approval.approval_retirement_canonical_received(native, dispatcher._request_futures[future][0])
        if os.environ.get('D33_FACTS'):
            Path(os.environ['D33_FACTS']).joinpath(phase + '_' + lock_kind + '.json').write_text(json.dumps({
                'same_outer': observed is outer, 'original_io_in_chain': phase == 'closeout', 'cause_unchanged': True, 'native_context': True, 'callback_closed': True,
                'handler_calls': tool.calls, 'terminal_acceptance': False, 'future_retained_after_cleanup': True,
                'permission_exists': seen['handle'].path.exists(), 'request_status': [read_json_file(p).get('status') for p in paths],
            }, indent=2))


@pytest.mark.parametrize('lock_kind', ['permission', 'json'])
def test_projection_repair_preserves_canonical_approval_and_never_replays(tmp_path, monkeypatch, lock_kind):
    from agent_py_agent.agent.gateway_parts.recovery import repair_gateway_terminal_projections

    with http_case(tmp_path, monkeypatch, lock_kind) as (world, seen, tool, dispatcher, submit):
        failed = []
        writer = request_worker.recovery.update_json_file_atomic

        def fail(path, update, **kwargs):
            if path.parent == world.paths.responses and path.stem == seen['first_request']:
                failed.append(path)
                raise OSError(errno.EIO, 'synthetic response projection failure')
            return writer(path, update, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(request_worker.recovery, 'update_json_file_atomic', fail)
            future, first = submit('projection-failure')
        request_id = first['request_id']
        canonical = world.paths.terminal / (request_id + '.json')
        original = kept_bytes(canonical)
        assert json.loads(original)['status'] == 'cancelled'
        response = world.paths.responses / (request_id + '.json')
        assert failed and set(failed) == {response} and not kept_exists(response)
        native = seen['error']
        assert future.exception() is native and native._retirement_origin.callback_closed
        assert approval.approval_retirement_canonical_received(native, dispatcher._request_futures[future][0])
        dispatcher._collect_request_futures()
        assert future in dispatcher._request_futures and seen['handle'].path.exists()
        projected, errors = repair_gateway_terminal_projections(world.paths, agent=world.agent, full_scan=True)
        assert projected == 1 and not errors
        assert read_json_file(response)['id'] == request_id and read_json_file(response)['status'] == 'cancelled'
        assert kept_bytes(canonical) == original and tool.calls == 0
        seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._collect_request_futures()
        assert future not in dispatcher._request_futures
        second, following = submit('next-after-projection-failure')
        assert second is not future and second.exception() is None
        following_path = world.paths.terminal / (following['request_id'] + '.json')
        _drive_followup_until(dispatcher.tick, lambda: kept_exists(following_path), time.monotonic() + 5,
                              waiting_for=following['request_id'])
        terminal = read_json_file(following_path)
        assert terminal['status'] == 'done' and terminal['ok']
        assert seen['followup_params'].task_attributes['conversation_thread_id'] == seen['thread_id']


def test_actual_http_outer_unknown_preserves_type_and_debt_priority(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import runtime_mixin
    from agent_py_agent.agent.backends.bounded_call import (
        BoundedCallExitUnconfirmedError,
    )
    from agent_py_agent.agent.gateway_parts.request_errors import request_resource_exit_unconfirmed
    from agent_py_agent.tests.test_bounded_call_error_origin import held_call

    with http_case(tmp_path, monkeypatch, 'permission') as (world, seen, tool, dispatcher, submit), ExitStack() as physical:
        actual = {}

        def fail_terminal(*args, **kwargs):
            error, call = physical.enter_context(held_call(monkeypatch))
            assert call.worker.is_alive()
            assert error._call_origin is call
            actual['error'] = error
            raise error

        monkeypatch.setattr(runtime_mixin, 'update_runtime_fact_terminal_if_enabled', fail_terminal)
        future, _ = submit('outer-bounded-call')
        assert 'error' in actual, repr(future.exception())
        outer, native = actual['error'], seen['error']
        assert future.exception() is outer and approval.find_approval_retirement_error(outer) is native
        assert type(outer) is BoundedCallExitUnconfirmedError
        assert request_resource_exit_unconfirmed(outer)
        assert native._retirement_origin.run_receipts == () and tool.calls == 0
        assert native._retirement_origin.callback_closed
        assert native._retirement_origin.observation.terminal_acceptance is None
        assert not tuple(kept_glob(world.paths.terminal, '*.json'))
        processing = read_json_file(world.paths.processing / (seen['first_request'] + '.json'))
        assert processing['status'] == 'processing'
        # 只有原调用现场登记过具体观察才可回读；原 Future 和 claim 仍保留未结责任。
        if 'execution_outcome' in processing:
            assert processing['execution_outcome']['status'] == 'unknown'
            assert processing['execution_outcome']['call_id'] == outer.call_id
        seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._collect_request_futures()
        assert future in dispatcher._request_futures and future.exception() is outer
        assert not approval.complete_approval_retirement_future(outer, dispatcher._request_futures[future][0])


# LLM: 只用原 GatewayRequestContinuations 与原认领重试计时停泊（ParkedFutureGroup([Future()])，永不“物理退出”）；
#   生成器在计时恢复后抛原异常或正常返回，TUI local/main 与飞书 owner 两种续片 owner 同判。
# 函数用途: 证明计时停泊后的终态直接交付同一原 Future，不因旧停泊未退出而向已结束的生成器反复重发、吞掉原异常。
@pytest.mark.parametrize('owner_key', ['local/main', 'ou_timer_park'], ids=['tui-local-main', 'feishu-owner'])
@pytest.mark.parametrize('ending', ['error', 'value'])
def test_terminal_slice_after_claim_retry_timer_park_settles_original_future(tmp_path, owner_key, ending):
    from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations

    claim = GatewayClaim(tmp_path / 'timer-park.json', 'timer-park', 'timer-park-attempt', 1, 'gateway')
    claim.path.write_text(json.dumps({
        'id': claim.request_id, 'status': 'processing', 'execution_attempt_id': claim.execution_attempt_id,
        'lease_epoch': claim.lease_epoch, 'lease_owner': claim.lease_owner,
    }), encoding='utf-8')
    outer = OSError(errno.EIO, 'synthetic body failure after claim retry park')
    slices = []

    def steps():
        slices.append('start')
        yield from request_worker._wait_claim_retry(0.01, True)
        slices.append('resumed')
        if ending == 'error':
            raise outer
        return 'done'

    body = DurableDaemonThreadPoolExecutor(1, thread_name_prefix='timer-park-body')
    ready = DurableDaemonThreadPoolExecutor(1, thread_name_prefix='timer-park-ready')
    reactor = GatewayRequestContinuations(body, max_running=1, max_owner_running=1, ready_executor=ready)
    try:
        future = reactor.submit(claim, steps, owner_key=owner_key)
        if ending == 'error':
            assert future.exception(5) is outer
        else:
            assert future.result(5) == 'done'
        assert slices == ['start', 'resumed']
        reactor.drain(cancel_active=False).result(5)
    finally:
        reactor.drain()
        body.shutdown(wait=False, cancel_futures=True)
        ready.shutdown(wait=False, cancel_futures=True)
