"""A settled new chat keeps only its content files; everything that only mattered while it ran retires.

Synthetic homes under tmp_path only: Echo backend, the real gateway ask/finish path and the registered
owner ledger lane, for local/main (TUI) and a Feishu owner alike. No adapter, model service or live home.
"""
from __future__ import annotations

import json
import os
import statistics
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ledger_gc
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_client import (
    GatewayAskExecutionOptions,
    GatewayAskParams,
    _gateway_conversation_payload,
    _gateway_identity_metadata,
    gateway_request_workspace_payload,
)
from agent_py_agent.agent.gateway_parts.request_context import GatewayAskRunContext
from agent_py_agent.agent.gateway_parts.request_execution import _run_gateway_ask
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests import test_turn_transition_lock_retire as turn

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX directory fd and flock lifecycle")

CHANNELS = ("tui", "feishu")
# Spelled out (not imported) so the same file also runs against the base tree.
GRACE = 3600
_RELEASE_1208 = "155d6e71a514093a82a6c9c988487b53176a606f"


@pytest.fixture(scope="module", params=CHANNELS)
def owner(request, tmp_path_factory):
    """One warmed physical owner per channel; every test opens its own new chat in it."""
    channel = request.param
    agent = turn._agent(tmp_path_factory.mktemp(f"settle-{channel}"), channel)
    _chat(agent, channel, "warm")
    return channel, agent


def _chat(agent, channel, session, number=0):
    """One real gateway-shaped turn (processing -> _run_gateway_ask -> worker finish); returns the thread id."""
    paths = (gateway_paths(agent) if channel == "tui" else
             gateway_paths_from_root(agent.home_paths.root / "owners/local/main/workspace/runtime/services/gateway"))
    rid = f"settle-{channel}-{session}-{number}"
    prompt = f"Synthetic turn {session} {number}"
    if channel == "feishu":
        conversation = {"channel": "feishu", "channel_conversation_id": f"oc_{session}",
                        "channel_user_id": "ou_synthetic", "canonical_user_id": "ou_synthetic"}
        req = dict(prompt=prompt, save=True, source="http:feishu", conversation=conversation,
                   metadata={"channel": "feishu", "message_id": f"om_{session}_{number}"})
    else:
        ask = GatewayAskParams(prompt=prompt, chat_session_id=f"chat-{session}", interactive_approvals=True,
                               rich_transcript=True, tui_streaming=True, cli_chat_style=True, sealed_chunk_replay=True)
        conversation = _gateway_conversation_payload(ask)
        meta = _gateway_identity_metadata(ask, conversation)
        meta.update(message_id=rid, user_id=ask.canonical_user_id, host_path_display="basename")
        opts = GatewayAskExecutionOptions(save=True, tool_approval=True, rich_transcript=True, tui_streaming=True,
                                          cli_chat_style=True, sealed_chunk_replay=True)
        root = str(agent.effective_workspace_root)
        req = dict(goal=prompt, source="http:chat", priority="interactive", metadata=meta,
                   user_id=ask.canonical_user_id, conversation=conversation,
                   workspace=gateway_request_workspace_payload(root, [root]), **opts.to_payload())
    req.update(kind="ask", id=rid, status="processing", turn_phase="open", execution_attempt_id=f"attempt-{rid}",
               owner_id=agent.home_paths.owner_id)
    path = paths.processing / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(req), encoding="utf-8")
    result = _run_gateway_ask(GatewayAskRunContext(agent, req, path, paths.responses / path.name, rid,
                                                   lambda _chunk: None))
    assert result.runtime_status == "ok" and not result.conversation_persist_degraded
    row = json.loads(path.read_text())
    turn._finish(agent, paths, path, row)
    return row["conversation_claim"]["thread_id"]


def _thread_files(agent, thread_id):
    """Every per-thread file of this chat (owner-relative name -> bytes), incl. its channel transition locks."""
    store = agent.conversation_store
    owner = Path(agent.home_paths.owner_home_dir)
    thread = store.threads.load(thread_id)
    channels = set()
    if thread is not None:
        import hashlib

        from agent_py_agent.agent.conversation.store_threads import _binding_key

        for b in thread.channel_bindings:
            key = _binding_key(b.channel, b.channel_conversation_id, b.channel_user_id)
            channels.add(f".channel-{hashlib.sha256(key.encode()).hexdigest()}.lock")
    found = {}
    for base in (store.storage.root, owner / "persona"):
        for path in base.rglob("*"):
            if path.is_file() and (thread_id in path.name or path.name in channels):
                found[str(path.relative_to(owner))] = path.read_bytes()
    return found


def _long_term(agent, thread_id):
    from agent_py_agent.agent.conversation import usage_index

    store = agent.conversation_store
    owner = Path(agent.home_paths.owner_home_dir)
    usage_space = usage_index.resolve_usage_space(store.storage.model_usage_dir)
    usage_in_db = usage_space is not None and usage_index.is_space_marked(*usage_space)
    paths = (
        store.storage.thread_path(thread_id),
        store.storage.message_path(thread_id),
        *( () if usage_in_db else (store.storage.model_usage_dir / f"{thread_id}.jsonl",) ),
        owner / "persona/thread_prefix" / f"{thread_id}.json",
    )
    return {str(p.relative_to(owner)) for p in paths if p.is_file() or kept_files.active_ref(p) is None}


def _views(agent, thread_id, channel, session):
    """What history, list and binding/resume answer, from a fresh store on the same files."""
    # A thread created after the last thread_index pass lists PARTIAL on base too, until that lane runs again.
    _sweep_lane(agent, "thread_index", time.time() + GRACE + 600)
    store = ConversationStore(agent.conversation_store.storage.root, initialize=False)
    thread = store.threads.load(thread_id)
    binding = ("feishu", f"oc_{session}", "ou_synthetic") if channel == "feishu" else None
    if binding is None:
        b = thread.channel_bindings[0]
        binding = (b.channel, b.channel_conversation_id, b.channel_user_id)
    resolved = store.threads.resolve(channel=binding[0], channel_conversation_id=binding[1],
                                     channel_user_id=binding[2])
    listed, errors = store.threads.list_report(limit=200)
    assert not errors
    return {
        "thread": thread.to_dict(),
        "messages": [m.to_dict() for m in store.messages.recent(thread_id, limit=200)],
        "listed": thread_id in {t.thread_id for t in listed},
        "resolved": resolved.thread_id if resolved is not None else None,
    }


def _sweep(agent, now):
    # The owner maintenance order: the ledger lane, then the thread list index catches up on directory changes.
    turn._sweep_owner_ledgers(agent.home_paths, now)
    _sweep_lane(agent, "thread_index", now)


def _identities(agent, names):
    owner = Path(agent.home_paths.owner_home_dir)
    return {name: (owner / name).stat().st_ino for name in names}


def test_settled_new_chat_keeps_only_its_content_files(owner):
    channel, agent = owner
    thread_id = _chat(agent, channel, "settle")
    store = agent.conversation_store
    marker = store.messages.append_once({"thread_id": thread_id, "role": "assistant", "content": "synthetic note"},
                                        dedupe_key="settle-marker")
    before = _thread_files(agent, thread_id)
    long_term = _long_term(agent, thread_id)
    min_before = 4 if kept_files.active_ref(store.storage.thread_path(thread_id)) is not None else 13
    assert long_term < before.keys() and len(before) >= min_before
    views = _views(agent, thread_id, channel, "settle")
    usage = store.model_usage.summary(thread_id)
    _sweep(agent, time.time() + GRACE + 600)
    after = _thread_files(agent, thread_id)
    assert after.keys() == long_term, sorted(after.keys() ^ long_term)
    assert all(after[name] == before[name] for name in long_term)
    assert _views(agent, thread_id, channel, "settle") == views
    # Idempotent, and the other conversation lanes do not bring the retired names back.
    for kind in ("conversation_ledgers", "conversation_messages", "usage_sources", "thread_index"):
        _sweep_lane(agent, kind, time.time() + GRACE + 900)
    assert _thread_files(agent, thread_id) == after
    # The usage reader answers the same (it takes the ledger's own locks again, as any writer would).
    assert store.model_usage.summary(thread_id) == usage
    # The derived dedupe index is rebuilt from the transcript on demand: no duplicate, original id.
    again = store.messages.append_once({"thread_id": thread_id, "role": "assistant", "content": "synthetic note"},
                                       dedupe_key="settle-marker")
    assert again.message_id == marker.message_id
    assert _views(agent, thread_id, channel, "settle") == views


def _sweep_lane(agent, kind, now):
    from dataclasses import replace

    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        resolve_storage_lane,
        validate_lane_receipt,
    )

    lane = resolve_storage_lane(kind)
    request = StorageLaneRequest(kind, agent.home_paths, now, {}, StorageLaneBudget(128, 8 << 20, None),
                                 False, False, None, None)
    for _ in range(256):
        receipt = validate_lane_receipt(lane(request))
        if receipt["complete"]:
            return
        request = replace(request, cursor=receipt["cursor"])
    pytest.fail(f"{kind} lane did not finish its bounded pass")


def test_resumed_thread_after_settle_works_as_before(owner):
    channel, agent = owner
    thread_id = _chat(agent, channel, "resume")
    store = agent.conversation_store
    marker = store.messages.append_once({"thread_id": thread_id, "role": "assistant", "content": "kept"},
                                        dedupe_key="resume-marker")
    transcript = store.storage.message_path(thread_id).read_bytes()
    _sweep(agent, time.time() + GRACE + 600)
    assert _thread_files(agent, thread_id).keys() == _long_term(agent, thread_id)
    # The same chat continues on the same thread; history is append-only and the old dedupe key still holds.
    assert _chat(agent, channel, "resume", 1) == thread_id
    assert store.storage.message_path(thread_id).read_bytes().startswith(transcript)
    messages = store.messages.recent(thread_id, limit=200)
    assert [m.role for m in messages[-2:]] == ["user", "assistant"]
    assert len(messages) == len(transcript.splitlines()) + 2
    assert store.messages.append_once({"thread_id": thread_id, "role": "assistant", "content": "kept"},
                                      dedupe_key="resume-marker").message_id == marker.message_id
    claim = store.claims.load(thread_id)
    assert claim["status"] == "finished" and claim["thread_id"] == thread_id
    _sweep(agent, time.time() + GRACE + 600)
    assert _thread_files(agent, thread_id).keys() == _long_term(agent, thread_id)


@contextmanager
def _held_by_peer(lock):
    import fcntl
    import subprocess
    import sys

    code = ("import fcntl,sys,os;fd=os.open(sys.argv[1],os.O_RDWR);fcntl.flock(fd,fcntl.LOCK_EX);"
            "print('held',flush=True);sys.stdin.readline()")
    peer = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    try:
        assert peer.stdout.readline().strip() == "held"
        with open(lock, "rb") as probe, pytest.raises(BlockingIOError):
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        peer.stdin.write("\n")
        peer.stdin.flush()
        assert peer.wait(timeout=30) == 0


@pytest.mark.parametrize("condition", ["within_grace", "running_claim", "pending_wake", "pending_guidance",
                                       "busy_thread_lock"])
def test_active_chat_is_never_touched(owner, condition):
    channel, agent = owner
    session = f"active-{condition.replace('_', '-')}"
    thread_id = _chat(agent, channel, session)
    store = agent.conversation_store
    now = time.time() + GRACE + 600
    if condition == "within_grace":
        now = time.time() + GRACE / 2
    elif condition == "running_claim":
        assert store.claims.acquire({"thread_id": thread_id, "reason": "user_input", "lease_seconds": 30})
    elif condition == "pending_wake":
        store.wakes.raise_signal({"thread_id": thread_id, "reason": "agent_event", "summary": "synthetic"})
    elif condition == "pending_guidance":
        store.guidance.append({"target_type": "thread", "target_id": thread_id, "message": "synthetic follow-up"})
    before = _thread_files(agent, thread_id)
    inodes = _identities(agent, before)
    if condition == "busy_thread_lock":
        # One lock held by another process keeps every file of the chat: nothing is unlinked before all borrows.
        if kept_files.active_ref(store.storage.thread_path(thread_id)) is not None:
            lock = Path(agent.home_paths.owner_home_dir) / "persona" / "thread_prefix" / f"{thread_id}.json.lock"
        else:
            lock = store.storage.thread_path(thread_id).with_name(f"{thread_id}.json.lock")
        with _held_by_peer(lock):
            _sweep(agent, now)
    else:
        _sweep(agent, now)
    assert _thread_files(agent, thread_id) == before
    assert _identities(agent, before) == inodes


class _Crash(BaseException):
    pass


@pytest.mark.parametrize("crash_at", [1, 3, 6, 9])
def test_crash_mid_step_then_rerun_loses_nothing(owner, monkeypatch, crash_at):
    channel, agent = owner
    _sweep(agent, time.time() + GRACE + 600)  # earlier chats of this owner settle first; the crash hits this one
    thread_id = _chat(agent, channel, f"crash-{crash_at}")
    long_term = _long_term(agent, thread_id)
    before = _thread_files(agent, thread_id)
    views = _views(agent, thread_id, channel, f"crash-{crash_at}")
    settles = hasattr(ledger_gc, "retire_settled_thread")  # base tree: there is no step to interrupt
    if settles:
        retirable = sum(
            1 for name in (before.keys() - long_term)
            if name.endswith(".lock") or ".positions." in name or ".dedupe." in name
        ) or (len(before) - len(long_term))
        target_crash = ((crash_at - 1) % retirable) + 1 if crash_at > retirable else crash_at
        native, calls = ledger_gc.unlink_verified_leaf, []

        def crashing(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == target_crash:
                raise _Crash
            return native(*args, **kwargs)

        monkeypatch.setattr(ledger_gc, "unlink_verified_leaf", crashing)
        with pytest.raises(_Crash):
            _sweep(agent, time.time() + GRACE + 600)
        monkeypatch.undo()
        middle = _thread_files(agent, thread_id)
        assert long_term <= middle.keys() and len(middle) == len(before) - target_crash + 1
    # A rerun converges; a claim lock left by a crash between the claim and its lock is the owner L24's.
    _sweep(agent, time.time() + GRACE + 600)
    _sweep(agent, time.time() + 25 * 3600)
    after = _thread_files(agent, thread_id)
    assert all(after[name] == before[name] for name in long_term)
    assert _views(agent, thread_id, channel, f"crash-{crash_at}") == views
    if settles:
        assert after.keys() == long_term


_READ_1208 = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
root, thread_id, key, write = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == 'write'
store = ConversationStore(Path(root), initialize=False)
thread = store.threads.load(thread_id)
claim = store.claims.load(thread_id)
view = {'thread': thread.to_dict(), 'messages': [m.to_dict() for m in store.messages.recent(thread_id, limit=200)],
        'listed': thread_id in {t.thread_id for t in store.threads.list(limit=200)},
        'usage': store.model_usage.summary(thread_id),
        'claim_released': claim.get('status') in (None, 'finished', 'failed', 'cancelled') and 'load_error' not in claim}
if write:
    request = {'thread_id': thread_id, 'role': 'assistant', 'content': 'kept'}
    view['dedupe'] = store.messages.append_once(request, dedupe_key=key).message_id
    took = store.claims.acquire({'thread_id': thread_id, 'reason': 'user_input', 'lease_seconds': 30})
    view['acquired'] = took is not None and store.claims.finish(
        {'thread_id': thread_id, 'claim_id': took['claim_id'], 'status': 'finished'}) is not None
print(json.dumps(view, sort_keys=True))
"""


@pytest.fixture(scope="module")
def tree_1208(tmp_path_factory):
    from agent_py_agent.tests._old_release_trees import archive, has_history

    if not has_history():
        pytest.skip("the exact 1208 reader needs a local Git checkout; run this whole file there too")
    return archive(tmp_path_factory.mktemp("reader-1208") / "src", _RELEASE_1208)


# 退回 1208：先把库里的记录写回成旧文件，再让 1208 自己的程序去读写；之后再升上来，从旧文件重新接手。
def _back_to_1208(agent, tree, *args):
    from agent_py_agent.cli.kept_export import export_person
    from agent_py_agent.tests._old_release_trees import child

    owner_home = Path(agent.home_paths.owner_home_dir)
    export_person(owner_home)
    result = child(tree, _READ_1208, agent.conversation_store.storage.root, *args)
    kept_files.close_connections(owner_home, scope="user")
    return result


# 升上来以后：网关启动先把旧用量账、旧去重小库接回他自己的库；维护收掉不再需要的，他在别的对话里再说一句。
def _up_again(agent, channel, thread_id, now, other):
    from agent_py_agent.agent.gateway_parts.older_data_pass import _the_rest

    for _ in _the_rest(Path(agent.home_paths.owner_home_dir)):
        pass
    _sweep(agent, now)
    _chat(agent, channel, other)
    return _thread_files(agent, thread_id)


def test_1208_reads_settled_threads_and_reupdate_settles_again(owner, tree_1208):
    channel, agent = owner
    thread_id = _chat(agent, channel, "rollback")
    store = agent.conversation_store
    marker = store.messages.append_once({"thread_id": thread_id, "role": "assistant", "content": "kept"},
                                        dedupe_key="rollback-marker")
    unsettled = _back_to_1208(agent, tree_1208, thread_id, "rollback-marker", "read")
    settled_files = _up_again(agent, channel, thread_id, time.time() + GRACE + 600, "first")
    # 1208 answers the same on the retired layout and rebuilds what it needs (dedupe, claim, locks) itself.
    assert _back_to_1208(agent, tree_1208, thread_id, "rollback-marker", "read") == unsettled
    written = _back_to_1208(agent, tree_1208, thread_id, "rollback-marker", "write")
    assert written["dedupe"] == marker.message_id and written["acquired"] is True
    assert {k: v for k, v in written.items() if k not in ("dedupe", "acquired")} == unsettled
    # Updating again: what the old version re-created is settled again.
    final = _up_again(agent, channel, thread_id, time.time() + 2 * GRACE + 600, "second")
    long_term = _long_term(agent, thread_id)
    assert all(final[name] == settled_files[name] for name in long_term)
    assert final.keys() == settled_files.keys()


def _lane_cpu_ms(agent, now, *, base, monkeypatch):
    """CPU ms of each bounded conversation_ledgers slice for one full pass."""
    from dataclasses import replace

    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        resolve_storage_lane,
        validate_lane_receipt,
    )

    with monkeypatch.context() as patch:
        if base and hasattr(ledger_gc, "settled_claim"):
            patch.setattr(ledger_gc, "settled_claim", lambda *_args: None)
        lane = resolve_storage_lane("conversation_ledgers")
        request = StorageLaneRequest("conversation_ledgers", agent.home_paths, now, {},
                                     StorageLaneBudget(128, 8 << 20, None), False, False, None, None)
        samples = []
        for _ in range(256):
            start = time.thread_time()
            receipt = validate_lane_receipt(lane(request))
            samples.append((time.thread_time() - start) * 1000)
            if receipt["complete"]:
                return samples
            request = replace(request, cursor=receipt["cursor"])
    pytest.fail("ledger lane did not finish its bounded pass")


def test_maintenance_and_foreground_costs_stay_within_bars(owner, monkeypatch):
    channel, agent = owner
    threads = [_chat(agent, channel, f"cost-{n}") for n in range(3)]
    # Idle: nothing left to settle (everything settled first); 100 full lane passes per arm, arms interleaved
    # with alternating order. A tick runs one slice (the lane caps a slice at 25 ms wall), so p50 is per slice.
    now = time.time() + GRACE + 600
    # 同一个人的别的用例留下了没办完的对话（等着的补充说明、还在跑的领取）；每遍都要重新核它们，不算"没事可做"。
    for left in agent.conversation_store.storage.background_claims_dir.glob("*.json"):
        left.unlink()
    _sweep(agent, now)
    idle, passes = {False: [], True: []}, {False: [], True: []}
    for n in range(100):
        for base in ((True, False) if n % 2 else (False, True)):
            slices = _lane_cpu_ms(agent, now, base=base, monkeypatch=monkeypatch)
            idle[base].extend(slices)
            passes[base].append(sum(slices))
    assert min(len(idle[False]), len(idle[True])) >= 100
    print(f"{channel} idle slice p50 ms commit={statistics.median(idle[False]):.2f} "
          f"base={statistics.median(idle[True]):.2f}; slices commit={len(idle[False])} base={len(idle[True])}; "
          f"pass p50 ms commit={statistics.median(passes[False]):.2f} base={statistics.median(passes[True]):.2f}")
    # When kept_files splits an idle pass into ~2 slices ([~24ms, ~7ms]), per-slice median sits on a
    # 50/50 bimodal cliff edge; comparing full-pass p50 measures the exact settled_claim overhead.
    assert statistics.median(passes[False]) <= statistics.median(passes[True]) + 1.0
    # Working: three freshly finished chats to settle, every slice of the pass counted.
    working = {}
    for base in (True, False):
        fresh = [_chat(agent, channel, f"cost-{base}-{n}") for n in range(3)]
        working[base] = _lane_cpu_ms(agent, time.time() + GRACE + 600, base=base, monkeypatch=monkeypatch)
        assert fresh and threads
    p95 = {base: statistics.quantiles(samples, n=20)[-1] if len(samples) > 1 else samples[0]
           for base, samples in working.items()}
    print(f"{channel} working slice p95 ms commit={p95[False]:.2f} base={p95[True]:.2f}")
    assert p95[False] <= p95[True] + 100
    # Foreground write on a settled thread re-creates the lock it takes (O_CREAT|O_EXCL, no fsync:
    # nofollow_fs.open_private_lock_at_path_tightened): compare with the lock present. The bar is on the
    # writer thread's CPU; wall p95 of an fsyncing append swings by 100+ ms between identical arms on a busy
    # host (base vs base), so it is printed, not asserted.
    store = agent.conversation_store
    path = store.storage.message_path(threads[0])
    lock = path.with_name(path.name + ".lock")
    cpu, wall = {True: [], False: []}, {True: [], False: []}
    for n in range(100):
        for retired in ((False, True) if n % 2 else (True, False)):
            if retired and lock.exists():
                lock.unlink()
            start, start_cpu = time.perf_counter(), time.thread_time()
            store.messages.append({"thread_id": threads[0], "role": "assistant", "content": f"w{n}"})
            cpu[retired].append((time.thread_time() - start_cpu) * 1000)
            wall[retired].append((time.perf_counter() - start) * 1000)
    cpu_p95, wall_p95 = ({retired: statistics.quantiles(samples, n=20)[-1] for retired, samples in arm.items()}
                         for arm in (cpu, wall))
    print(f"{channel} foreground append p95 ms cpu lock-retired={cpu_p95[True]:.2f} lock-kept={cpu_p95[False]:.2f}; "
          f"wall lock-retired={wall_p95[True]:.2f} lock-kept={wall_p95[False]:.2f}")
    assert cpu_p95[True] <= cpu_p95[False] + 50
