from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.agent_control import AgentControlError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli.chat_parts import tui_background_approvals as observation
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.tests.test_gateway_agent_control_service import _child_approval_request


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user('feishu', 'ou_wave_i')],
                ids=['local-main', 'feishu-scoped'])
def owner(request, tmp_path):
    return ensure_owner_home(tmp_path / 'home', request.param)


def _row(run_id):
    request = _child_approval_request(run_id, f'attempt-{run_id}')
    return {'run_id': run_id, 'request': request.to_dict()}


def _page(rows, *, cursor=None):
    return 200, {'ok': True, 'root_task_id': 'root-task', 'agent_permission_requests': rows,
                 'coverage': 'partial' if cursor else 'complete', 'next_cursor': cursor}


def _run_observer(monkeypatch, owner, responses, after_poll):
    runtime = TuiRuntime('owner-session')
    from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState

    navigation = TuiAgentNavigationState(runtime)
    navigation.background_approval_target = lambda: ('background-agent', 'background-thread', 1)
    agent = SimpleNamespace(owner_identity=owner.identity)
    requests, decisions, timestamps = [], [], []
    clock = SimpleNamespace(now=0.0, polled=0)

    def wait(interval):
        assert 0 < interval <= 1
        clock.now += interval
        if clock.polled != len(requests):
            clock.polled = len(requests)
            after_poll(clock.polled, runtime, decisions)

    def post(original_agent, path, payload, *, timeout):
        assert original_agent.owner_identity == owner.identity
        assert payload['conversation_id'] == 'owner-session'
        if path == '/client/agent-permission':
            decisions.append(payload)
            return 200, {'ok': True}
        if payload['operation'] == 'close':
            return 200, {'ok': True}
        assert payload['operation'] == 'observe'
        response = responses[len(requests)]
        if payload.get('cursor'):
            assert clock.now - timestamps[-1] == pytest.approx(.2)
        timestamps.append(clock.now)
        requests.append(payload)
        if isinstance(response, OSError):
            raise response
        return response

    class InlineThread:
        def __init__(self, *, target, **_options):
            self.target = target

        def start(self):
            self.target()

    stop = SimpleNamespace(is_set=lambda: clock.polled == len(responses), wait=wait)
    monkeypatch.setattr(observation, 'threading', SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(observation, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(observation, 'post_gateway_json', post)
    observation.start_background_approval_observation(agent, navigation, stop)
    return requests, decisions


@pytest.mark.parametrize('failure', [(503, {}), (200, {'ok': True, 'coverage': 'complete'}), OSError('unavailable')])
def test_failed_poll_keeps_pending_and_rechecks_same_request_on_recovery(owner, monkeypatch, failure):
    row = _row('kept')
    permission_id = row['request']['permission_id']
    first = []

    def check(step, runtime, decisions):
        queue = runtime._permission_coordinator
        active = queue.active_controller()
        if step == 1:
            assert active is not None
            first.append(active)
        elif step <= 3:
            assert active is first[0] and not queue._resolved_external
            if step == 2:
                assert not runtime.resolve_permission(permission_id, 'denied') and not decisions
            else:
                assert runtime.resolve_permission(permission_id, 'denied')

    requests, decisions = _run_observer(monkeypatch, owner, [_page([row]), failure, _page([row])], check)
    assert len({request['view']['view_id'] for request in requests}) == 1
    assert [item['request'] for item in decisions] == [row['request']]


def test_partial_pages_show_positives_and_only_complete_union_removes_missing(owner, monkeypatch):
    kept, obsolete, later = (_row(name) for name in ('kept', 'obsolete', 'later'))
    expected = [{'kept', 'obsolete'}, {'kept', 'obsolete'}, {'kept', 'later'}]

    def check(step, runtime, _decisions):
        queue = runtime._permission_coordinator
        assert {entry.run_id for entry in queue._external.values()} == expected[step - 1]
        assert len(queue._resolved_external) == int(step == 3)

    requests, _ = _run_observer(monkeypatch, owner, [
        _page([kept, obsolete]), _page([kept], cursor='page-two'), _page([later]),
    ], check)
    assert [request.get('cursor') for request in requests] == [None, None, 'page-two']


def test_partial_recovery_does_not_reenable_old_request_until_it_is_observed(owner, monkeypatch):
    kept, other = _row('kept'), _row('other')
    permission_id = kept['request']['permission_id']

    def check(step, runtime, decisions):
        assert runtime.store.snapshot().permission.permission_id == permission_id
        if step in (2, 3):
            assert not runtime.resolve_permission(permission_id, 'denied') and not decisions
        elif step == 4:
            assert runtime.resolve_permission(permission_id, 'denied')

    _, decisions = _run_observer(monkeypatch, owner, [
        _page([kept]), (503, {}), _page([other], cursor='page-two'), _page([kept]),
    ], check)
    assert [item['request'] for item in decisions] == [kept['request']]


def test_local_gateway_conflict_surfaces_without_settling_permission():
    runtime = TuiRuntime('owner-session')
    permission = _child_approval_request('local-gateway')
    controller = runtime.command_permission_controller('local-gateway')

    def conflicting_write(_request, _decision):
        raise AgentControlError(409, 'APPROVAL_DECISION_CONFLICT', '审批已有不同决定。')

    controller.configure_gateway_sink(conflicting_write)
    controller.open(permission)
    assert not runtime.resolve_permission(permission.permission_id, 'denied')
    assert runtime.notice() == '审批已有不同决定。'
    assert runtime.store.snapshot().permission.permission_id == permission.permission_id
