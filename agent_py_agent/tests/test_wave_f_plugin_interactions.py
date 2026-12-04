from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.interactions import ResponseTickets
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, _owner_id
from agent_py_agent.tests.test_plugin_host_v2_interactions import Host

_LOCAL = OwnerIdentity.local_main()
_FEISHU = OwnerIdentity("feishu", "user", "ou_wave_f")
_ACTIONS = {
    "task_credential": "interactions.inputs.respond",
    "tool_approval": "interactions.approvals.respond",
}


class OwnerHost:
    def __init__(self, root):
        self.hosts = {}
        for owner in (_LOCAL, _FEISHU):
            host = Host(root / owner.provider)
            host.owner = owner
            host.store.threads.write(ConversationThread("thread-one", "actor", owner_id=_owner_id(owner)))
            self.hosts[owner] = host

    def resolve(self, authorized):
        return self.hosts[authorized.effective_owner].resolve(authorized)

    def revalidate(self, authorized):
        self.hosts[authorized.effective_owner].revalidate(authorized)

    def issue(self, tickets, owner, kind, *, expires_at=1000):
        host = self.hosts[owner]
        row = {"interaction_id": "card-one", "thread_id": "thread-one", "run_id": "task-one",
               "kind": kind, "revision": 1, "expires_at": expires_at}
        reader = host.auth("interactions.pending_approvals.list", {"thread_id": "thread-one"})
        return tickets.issue(reader, row, None, {"decision": "cancel"})

    def call(self, owner, kind, token, key="response-key-0001"):
        return self.hosts[owner].auth(_ACTIONS[kind], {"interaction_id": "card-one",
            "expected_revision": 1, "response_ticket": token}, key)


@pytest.mark.parametrize("blocked_owner,other_owner", [(_FEISHU, _LOCAL), (_LOCAL, _FEISHU)])
@pytest.mark.parametrize("completion", ["cancelled", "unknown", "not_started"])
def test_blocked_input_leaves_other_owner_free_and_guards_single_ticket(tmp_path, blocked_owner, other_owner, completion):
    host = OwnerHost(tmp_path)
    now = 100
    tickets = ResponseTickets(host, lambda *_: None, clock=lambda: now)
    token = host.issue(tickets, blocked_owner, "task_credential")
    first = host.call(blocked_owner, "task_credential", token)
    conflicting = host.call(blocked_owner, "task_credential", token, "response-key-0002")
    entered, release = Event(), Event()

    def blocked_response(*_):
        entered.set()
        assert release.wait(10)
        if completion == "unknown":
            raise OSError("提交结果不可知")
        if completion == "not_started":
            raise HostAPIError("REVISION_CONFLICT", 409)
        return "cancelled"

    def must_not_respond(*_):
        pytest.fail("同票据执行了第二次原业务提交")

    def other_response():
        other_token = host.issue(tickets, other_owner, "tool_approval")
        other = host.call(other_owner, "tool_approval", other_token)
        return tickets.consume(other, lambda *_: "decided")

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(tickets.consume, first, blocked_response)
        try:
            assert entered.wait(5)
            other = pool.submit(other_response)
            assert other.result(timeout=5) == {"interaction_id": "card-one", "status": "decided", "replayed": False}
            with pytest.raises(HostAPIError, match="OUTCOME_UNKNOWN"):
                tickets.consume(first, must_not_respond)
            with pytest.raises(HostAPIError, match="IDEMPOTENCY_CONFLICT"):
                tickets.consume(conflicting, must_not_respond)
            if completion == "cancelled":
                now = 160
                assert pool.submit(other_response).result(timeout=5)["status"] == "decided"
        finally:
            release.set()

        if completion == "cancelled":
            assert pending.result(timeout=5)["replayed"] is False
            assert tickets.consume(first, must_not_respond)["replayed"] is True
        elif completion == "unknown":
            with pytest.raises(HostAPIError, match="OUTCOME_UNKNOWN"):
                pending.result(timeout=5)
            with pytest.raises(HostAPIError, match="OUTCOME_UNKNOWN"):
                tickets.consume(first, must_not_respond)
        else:
            with pytest.raises(HostAPIError, match="REVISION_CONFLICT"):
                pending.result(timeout=5)
            assert tickets.consume(conflicting, lambda *_: "cancelled")["replayed"] is False


@pytest.mark.parametrize("card_expiry,expected_expiry", [(1000, 230), (180, 180), (170, None)])
def test_ticket_ttl_uses_time_at_lock_acquisition(tmp_path, card_expiry, expected_expiry):
    host = OwnerHost(tmp_path)
    now = 100
    tickets = ResponseTickets(host, lambda *_: None, clock=lambda: now)

    @contextmanager
    def delayed_lock():
        nonlocal now
        now = 170
        yield

    tickets._lock = delayed_lock()
    if expected_expiry is None:
        with pytest.raises(HostAPIError, match="INTERACTION_EXPIRED"):
            host.issue(tickets, _LOCAL, "tool_approval", expires_at=card_expiry)
    else:
        token = host.issue(tickets, _FEISHU, "tool_approval", expires_at=card_expiry)
        assert tickets._tickets[token]["record"].expires_at == expected_expiry
