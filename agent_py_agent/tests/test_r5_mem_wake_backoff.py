"""r5-mem 1c: a wake whose attempt ledger is backed off must not keep its owner loaded, and must never be lost.

Retirement (readiness), seeding (discovery) and the wake summary all wait for the ledger's next_attempt_at.
A due attempt, a new signal, or an attempts-dir change (new inode, delete) still wakes the owner at once.
Synthetic owners and temporary homes only; Feishu scoped owner and local/main take the same path.
"""
import time

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_wake_attempts import WakeAttemptStart
from agent_py_agent.agent.conversation.wake_poison import WAKE_VERDICT_FAILURE, WakeAttemptVerdict
from agent_py_agent.agent.owner_wake_discovery import (
    OwnerRetirementState,
    owner_retirement_readiness,
)

FAILED = WakeAttemptVerdict(WAKE_VERDICT_FAILURE, "error:R5MEM_DELIVERY_FAILED")


@pytest.fixture(params=[("local", "main"), ("providers", "feishu", "users", "ou_r5mem_backoff")],
                ids=["local-main", "feishu"])
def owner_home(tmp_path, request):
    home = tmp_path.joinpath("owners", *request.param)
    home.mkdir(parents=True)
    return home


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])
    return now


def _backed_off_wake(owner_home, clock):
    store = ConversationStore(owner_home / "conversations")
    store.threads.write(ConversationThread(thread_id="thread-a", canonical_user_id="u"))
    signal = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "subagent_runner_finished",
                                       "summary": "synthetic", "now": clock[0]})
    due = store.wakes.attempts.record(signal, FAILED, now=clock[0]).state.next_attempt_at
    assert due > clock[0]
    return store, signal, due


def _readiness(owner_home):
    return owner_retirement_readiness(owner_home, deadline=time.monotonic() + 30)


def _hard(owner_home):
    deadlines = []
    return discovery._owner_has_hard_facts(owner_home, deadline_out=deadlines), deadlines


def _seeded(owner_home):
    owners = next(parent for parent in owner_home.parents if parent.name == "owners")
    return [owner.owner_id for owner in discovery.discover_wake_pending_owner_page(owners).hard_owners]


def test_backed_off_wake_lets_owner_retire_and_reloads_it_when_due(owner_home, clock):
    store, _signal, due = _backed_off_wake(owner_home, clock)
    clock[0] += 1
    # Summary not built yet (cold owner): readiness and discovery read the ledger directly.
    assert _readiness(owner_home) is OwnerRetirementState.SETTLED
    assert _hard(owner_home) == (False, [due])
    # local/main is the base owner and stays loaded; discovery never seeds it, so seeding is checked for Feishu only.
    feishu = owner_home.name == "ou_r5mem_backoff"
    assert not feishu or _seeded(owner_home) == []
    # Built summary: the backed-off wake is a dated row, not a pending signal.
    root = store.storage.root
    owner_id = discovery._pending_owner_id(owner_home)
    assert discovery.owner_wake_schedule(owner_home, owner_id, root) == (True, False, due)
    assert _readiness(owner_home) is OwnerRetirementState.SETTLED
    assert _hard(owner_home)[0] is False
    # The attempt comes due: the owner is present again and gets seeded, without a summary rebuild.
    # A fact-cache entry made before the due time must expire by it (wall and monotonic clocks move together).
    cached = discovery._cached_owner_fact_kind(str(owner_home))
    assert cached is None or cached.valid_until <= time.monotonic() + (due - clock[0]) + 1
    discovery._drop_owner_fact_kind(str(owner_home))
    clock[0] = due
    assert discovery.owner_wake_schedule(owner_home, owner_id, root, advance=False) == (True, True, None)
    assert _readiness(owner_home) is OwnerRetirementState.PRESENT
    assert _hard(owner_home)[0] is True
    assert not feishu or _seeded(owner_home) == ["ou_r5mem_backoff"]


@pytest.mark.parametrize("change", ["new_signal", "ledger_removed", "ledger_replaced_in_flight"])
def test_new_signal_or_attempts_change_still_wakes_owner(owner_home, clock, change):
    store, signal, due = _backed_off_wake(owner_home, clock)
    clock[0] += 1
    root = store.storage.root
    owner_id = discovery._pending_owner_id(owner_home)
    assert discovery.owner_wake_schedule(owner_home, owner_id, root) == (True, False, due)
    assert _hard(owner_home)[0] is False
    if change == "new_signal":
        store.wakes.raise_signal({"thread_id": "thread-a", "reason": "agent_event", "summary": "next",
                                  "dedupe_key": "r5mem-second", "now": clock[0]})
    elif change == "ledger_removed":
        store.wakes.attempts.discard(signal.wake_signal_id)
    else:
        # An attempt starts: the ledger is rewritten (atomic replace, new inode) with the attempt in flight.
        store.wakes.attempts.begin(signal, WakeAttemptStart(claim_id="r5mem-claim"), now=clock[0])
    assert discovery.owner_wake_schedule(owner_home, owner_id, root, advance=False) == (False, False, None)
    assert _readiness(owner_home) is OwnerRetirementState.PRESENT
    assert _hard(owner_home)[0] is True
    assert discovery.owner_wake_schedule(owner_home, owner_id, root)[:2] == (True, True)
