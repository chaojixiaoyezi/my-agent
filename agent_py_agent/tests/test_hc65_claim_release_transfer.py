"""用真实文件锁和运行体交错核验会话 claim 的释放与接续。"""
from __future__ import annotations

import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.backends.bounded_call import (
    BoundedCallExitUnconfirmedError,
    call_with_deadline,
)
from agent_py_agent.agent.concurrency.interrupt import (
    interrupt_by_name,
    is_interrupted,
    register_interruptible,
)
from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunLaneRequest,
    conversation_claim_interrupt_name,
    conversation_run_lane,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_claims import (
    claim_release_generation,
    watch_claim_release,
)
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic

_OLD = {"execution_attempt_id": "attempt-1", "lease_epoch": 1}
_NEW = {"execution_attempt_id": "attempt-2", "lease_epoch": 2}


@pytest.fixture
def lane(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner",
        "channel": "internal",
        "channel_conversation_id": "conversation",
    })
    return store, thread.thread_id


def _request(thread_id, identity):
    return {
        "thread_id": thread_id,
        "task_id": "gateway:request",
        "recover_same_task_only": True,
        "gateway_execution_identity": identity,
        "lease_seconds": 600,
    }


def _proof(thread_id):
    return dict(request_id="request", thread_id=thread_id, predecessor=_OLD, successor=_NEW)


def _runner(store, thread_id, **options):
    return ConversationRunLaneRequest(
        store, thread_id, "gateway:request", "gateway_foreground", 600, 200,
        is_interrupted, **options,
    )


def test_local_exit_transfer_fences_old_heartbeat_and_late_finish(lane):
    store, thread_id = lane
    old_inside = threading.Event()
    old_leave = threading.Event()
    seen = {}

    def original():
        with conversation_run_lane(_runner(
            store, thread_id, gateway_execution_identity=_OLD, recover_same_task_only=True,
        )) as claim:
            seen.update(claim)
            old_inside.set()
            assert old_leave.wait(10)

    successor = {**_request(thread_id, _NEW), "claim_transfer": _proof(thread_id)}
    with ThreadPoolExecutor(3) as pool:
        original_future = pool.submit(original)
        try:
            assert old_inside.wait(10)
            assert pool.submit(store.claims.acquire, successor).result(10) is None
            assert store.claims.load(thread_id)["claim_id"] == seen["claim_id"]
        finally:
            old_leave.set()
        original_future.result(10)
        assert store.claims.renew({"thread_id": thread_id, "claim_id": seen["claim_id"]}) is None
        assert store.claims.acquire(_request(thread_id, _NEW)) is None
        with register_interruptible(conversation_claim_interrupt_name(seen["claim_id"])):
            assert store.claims.acquire(successor) is None
        contenders = [pool.submit(store.claims.acquire, successor) for _ in range(2)]
        winners = [future.result(10) for future in contenders]
    assert sum(row is not None for row in winners) == 1
    active = store.claims.load(thread_id)
    assert active["transfer"] == {**_proof(thread_id), "predecessor_claim_id": seen["claim_id"]}
    assert store.claims.finish({"thread_id": thread_id, "claim_id": seen["claim_id"], "status": "cancelled"}) is None
    assert store.claims.finish({
        "thread_id": thread_id, "expected_task_id": "gateway:request",
        "expected_gateway_execution_identity": _OLD, "recover_same_task_only": True, "status": "cancelled",
    }) is None
    assert store.claims.load(thread_id) == active
    ended = store.claims.finish({"thread_id": thread_id, "claim_id": active["claim_id"], "status": "finished"})
    assert ended["status"] == "finished"
    assert store.claims.finish({"thread_id": thread_id, "claim_id": active["claim_id"], "status": "cancelled"}) is None
    assert store.claims.load(thread_id) == ended


@pytest.mark.parametrize("field,value", [
    ("thread_id", "another-thread"),
    ("request_id", "another-request"),
    ("predecessor", {"execution_attempt_id": "attempt-1", "lease_epoch": True}),
    ("successor", _OLD),
])
def test_mismatched_proof_retains_pinned_authority(lane, field, value):
    store, thread_id = lane
    with conversation_run_lane(_runner(
        store, thread_id, gateway_execution_identity=_OLD, recover_same_task_only=True,
    )):
        pass
    before = store.claims.load(thread_id)
    assert before["lane_exit"] == {"claim_id": before["claim_id"], "owner_process": before["owner_process"]}
    bad = {**_proof(thread_id), field: value}
    assert store.claims.acquire({**_request(thread_id, _NEW), "claim_transfer": bad}) is None
    assert store.claims.load(thread_id) == before


def test_release_between_refusal_and_wait_and_registered_interrupt(lane):
    store, thread_id = lane
    holder = store.claims.acquire({"thread_id": thread_id, "task_id": "holder", "lease_seconds": 600})
    refused = threading.Event()
    allow_recheck = threading.Event()

    def observe(_holder):
        refused.set()
        assert allow_recheck.wait(10)

    def waiter():
        with register_interruptible("test-claim-wait"):
            with conversation_run_lane(_runner(store, thread_id, on_refused=observe, wait_seconds=5)):
                return True

    def start(pool):
        refused.clear()
        allow_recheck.clear()
        return pool.submit(waiter)

    with ThreadPoolExecutor(1) as pool:
        future = start(pool)
        try:
            assert refused.wait(10)
            assert store.claims.finish({"thread_id": thread_id, "claim_id": holder["claim_id"], "status": "finished"})
        finally:
            allow_recheck.set()
        assert future.result(10)
        holder = store.claims.acquire({"thread_id": thread_id, "task_id": "holder", "lease_seconds": 600})
        future = start(pool)
        try:
            assert refused.wait(10)
            assert interrupt_by_name("test-claim-wait")
        finally:
            allow_recheck.set()
        with pytest.raises(InterruptedError):
            future.result(10)
    assert store.claims.load(thread_id)["claim_id"] == holder["claim_id"]


def _child_claim(root, thread_id, pipe, *, release):
    with pipe:
        store = ConversationStore(root)
        request = {"thread_id": thread_id, "task_id": "child", "lease_seconds": 600} if release else (
            _request(thread_id, _OLD)
        )
        claim = store.claims.acquire(request)
        assert claim is not None
        pipe.send(claim["claim_id"])
        assert pipe.recv() == "leave"
        if release:
            assert store.claims.finish({"thread_id": thread_id, "claim_id": claim["claim_id"], "status": "finished"})


@pytest.mark.parametrize("release", [False, True])
def test_native_process_exit_or_cross_process_release(lane, release):
    store, thread_id = lane
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_child_claim, args=(store.storage.root, thread_id, child), kwargs={"release": release})
    process.start()
    child.close()
    try:
        assert parent.poll(35), "子进程未发布原 claim"
        predecessor_id = parent.recv()
        if release:
            refused = threading.Event()

            def waiter():
                with conversation_run_lane(_runner(store, thread_id, on_refused=lambda _: refused.set(), wait_seconds=5)) as claim:
                    return claim

            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(waiter)
                assert refused.wait(10)
                parent.send("leave")
                assert future.result(10)["previous_claim"]["claim_id"] == predecessor_id
        else:
            successor = {**_request(thread_id, _NEW), "claim_transfer": _proof(thread_id)}
            assert store.claims.acquire(successor) is None
            parent.send("leave")
            process.join(15)
            assert process.exitcode == 0
            assert store.claims.acquire(_request(thread_id, _NEW)) is None
            assert store.claims.acquire(successor)["transfer"]["predecessor_claim_id"] == predecessor_id
    finally:
        parent.close()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
        assert not process.is_alive()
        assert process.exitcode == 0
        process.close()


def test_claim_of_1117_without_a_generation_goes_to_the_same_request_once_its_process_is_gone(lane):
    """1117 的 claim 上没有执行代次。原进程还在就不让；进程没了，同一请求拿着自己记的上一代就能接着做，别的请求不行。"""
    store, thread_id = lane
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_child_claim, args=(store.storage.root, thread_id, child), kwargs={"release": False})
    process.start()
    child.close()
    try:
        assert parent.poll(35), "子进程未发布原 claim"
        predecessor_id = parent.recv()
        path = store.storage.background_claim_path(thread_id)
        update_json_file_atomic(path, lambda row: {key: value for key, value in row.items() if key != "gateway_execution_identity"})
        successor = {**_request(thread_id, _NEW), "claim_transfer": _proof(thread_id)}
        assert store.claims.acquire(successor) is None
        parent.send("leave")
        process.join(15)
        assert process.exitcode == 0
        other = {**successor, "task_id": "gateway:another", "claim_transfer": {**_proof(thread_id), "request_id": "another"}}
        for refused in (_request(thread_id, _NEW), other, {**successor, "claim_transfer": {**_proof(thread_id), "predecessor": None}}):
            assert store.claims.acquire(refused) is None
        taken = store.claims.acquire(successor)
        assert taken["transfer"] == {**_proof(thread_id), "predecessor_claim_id": predecessor_id}
    finally:
        parent.close()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()


def test_expired_pinned_claim_from_unverifiable_source_is_not_replaced(lane):
    store, thread_id = lane
    with conversation_run_lane(_runner(
        store, thread_id, gateway_execution_identity=_OLD, recover_same_task_only=True,
    )) as old:
        pass
    path = store.storage.background_claim_path(thread_id)
    unknown = update_json_file_atomic(path, lambda row: {
        **row, "expires_at": 2, "owner_process": {**row["owner_process"], "host_id": "unknown-source"},
    })
    assert unknown["lane_exit"]["owner_process"] != unknown["owner_process"]
    refused = []
    assert store.claims.acquire({
        **_request(thread_id, _NEW), "claim_transfer": _proof(thread_id),
        "refusal_observer": refused.append, "now": 1000,
    }) is None
    assert refused[0]["holder_live"] is True
    assert store.claims.load(thread_id) == unknown
    assert unknown["claim_id"] == old["claim_id"]


def test_only_committed_release_advances_registered_generation(lane):
    store, thread_id = lane
    holder = store.claims.acquire({"thread_id": thread_id, "task_id": "holder", "lease_seconds": 600})
    path = store.storage.background_claim_path(thread_id)
    wake = threading.Event()
    with watch_claim_release(path, wake) as release:
        generation = claim_release_generation(release)
        request = {"thread_id": thread_id, "status": "finished"}
        assert store.claims.finish({**request, "claim_id": "stale-claim"}) is None
        assert not wake.is_set()
        assert claim_release_generation(release) == generation
        assert store.claims.finish({**request, "claim_id": holder["claim_id"]})
        assert wake.is_set()
        assert claim_release_generation(release) == generation + 1
    with watch_claim_release(path, threading.Event()) as next_release:
        assert next_release is not release


def test_logical_result_does_not_release_a_live_bounded_worker(lane, monkeypatch):
    store, thread_id = lane
    logical_result = threading.Event()
    physical_exit = threading.Event()
    threads = []
    thread_run = threading.Thread.run

    def hold_worker_tail(thread):
        thread_run(thread)
        if thread.name.startswith("bounded-call:"):
            threads.append(thread)
            logical_result.set()
            assert physical_exit.wait(10)

    monkeypatch.setattr(threading.Thread, "run", hold_worker_tail)
    try:
        with pytest.raises(BoundedCallExitUnconfirmedError):
            with conversation_run_lane(_runner(
                store, thread_id, gateway_execution_identity=_OLD, recover_same_task_only=True,
            )):
                call_with_deadline(lambda: "result", deadline=time.monotonic() + 1,
                                   resource_key=object(), wait_for_exit=True)
        assert logical_result.is_set()
        assert threads[0].is_alive()
        old = store.claims.load(thread_id)
        assert "lane_exit" not in old
        assert store.claims.acquire({**_request(thread_id, _NEW), "claim_transfer": _proof(thread_id)}) is None
        assert store.claims.load(thread_id) == old
    finally:
        physical_exit.set()
        for thread in threads:
            thread.join(10)
            assert not thread.is_alive()
