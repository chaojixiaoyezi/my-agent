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


def _wake_order(monkeypatch, path, *, first):
    """Control only the order in which the filesystem hands us this queue."""
    page = discovery.directory_page

    def ordered(home, parts, *args, **kwargs):
        names, cursor, eof = page(home, parts, *args, **kwargs)
        if home.joinpath(*parts) == path.parent:
            names = sorted(names, key=lambda name: name != path.name, reverse=not first)
        return names, cursor, eof

    monkeypatch.setattr(discovery, "directory_page", ordered)


@pytest.mark.parametrize("first", [True, False], ids=["wake-first", "lock-first"])
def test_discovery_seeds_due_wake_after_separate_hard_probe(tmp_path, clock, monkeypatch, first):
    home = tmp_path / "owners/providers/feishu/users/ou_due"
    home.mkdir(parents=True)
    store, signal, due = _backed_off_wake(home, clock)
    path = store.storage.wake_signal_path(signal)
    path.with_name(path.name + ".lock").touch(exist_ok=True)
    _wake_order(monkeypatch, path, first=first)
    assert discovery.owner_wake_schedule(home, discovery._pending_owner_id(home), store.storage.root) == (True, False, due)
    clock[0] = due
    assert _hard(home)[0] is True
    assert _seeded(home) == ["ou_due"]
    assert store.wakes.pending_one(signal.wake_signal_id) is not None


@pytest.mark.parametrize("defer_again", [False, True])
def test_due_wake_survives_backed_off_sibling_tail_only_while_still_due(owner_home, clock, monkeypatch, defer_again):
    store, signal, due = _backed_off_wake(owner_home, clock)
    clock[0] = due
    sibling = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "subagent_runner_finished",
                                        "summary": "later", "now": clock[0]})
    assert store.wakes.attempts.record(sibling, FAILED, now=clock[0]).state.next_attempt_at > due
    _wake_order(monkeypatch, store.storage.wake_signal_path(signal), first=True)
    assert _hard(owner_home)[0] is True
    if defer_again:
        assert store.wakes.attempts.record(signal, FAILED, now=clock[0]).state.next_attempt_at > due
    assert _hard(owner_home)[0] is (not defer_again)


def test_paged_wake_rechecks_one_live_witness_without_starving_a_later_wake(tmp_path, monkeypatch):
    queue = tmp_path / "wake_queue/normal"
    queue.mkdir(parents=True)
    names = [f"wake-{n}.json" for n in range(130)]
    for name in names:
        (queue / name).touch()
    live = {names[0], names[-1]}
    reads = []

    def directory_page(home, parts, cursor, limit, **kwargs):
        start = cursor.get("offset", 0)
        return names[start:start + limit], {"offset": start + limit}, start + limit >= len(names)

    def matches(path):
        reads.append(path.name)
        return path.name in live

    monkeypatch.setattr(discovery, "directory_page", directory_page)
    for _ in range(8):
        reads.clear()
        found, complete = discovery._recovery_source_page(tmp_path, queue, [], matches=matches, store_root=tmp_path, recheck_wake=True)
        assert found and len(reads) <= 64
        if complete:
            break
    assert complete and reads[-1] == names[-1]
    live.remove(names[0])
    reads.clear()
    assert discovery._recovery_source_page(tmp_path, queue, [], matches=matches, store_root=tmp_path, recheck_wake=True) == (True, False)
    assert len(reads) <= 64 and reads[-1] == names[-1]
    live.clear()
    assert not discovery._recovery_source_page(tmp_path, queue, [], matches=matches, store_root=tmp_path, recheck_wake=True)[0]
