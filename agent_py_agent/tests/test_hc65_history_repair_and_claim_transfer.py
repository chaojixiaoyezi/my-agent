"""原会话账本的 WAL 竞争、线程分片与历史准备证明。"""
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_context, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_errors import DataCorruptionError

_HISTORY_WAIT_ERRORS = {
    "",
    "GATEWAY_HISTORY_INDEX_PENDING",
    "GATEWAY_HISTORY_LEDGER_VERSION_BUSY",
    "SQLITE_BUSY",
    "SQLITE_BUSY_SNAPSHOT",
    "SQLITE_LOCKED",
}


@pytest.mark.parametrize("origin", ["verified_empty", "no_coverage", "no_revision", "replaced", "large"])
def test_first_history_tail_requires_proven_empty_watermark(tmp_path, origin):
    store = ConversationStore(tmp_path)
    thread = store.threads.create().thread_id
    ledger = GatewayHistoryLedger(store)
    path = store.storage.message_path(thread)
    if origin == "replaced":
        store.messages.append({"thread_id": thread, "role": "user", "content": "old"})
    with ledger.connection() as conn:
        if origin != "no_coverage":
            assert ledger.catch_up(conn, thread)
        if origin == "no_revision":
            conn.execute("DELETE FROM coverage_revision WHERE thread=?", (thread,))
    if origin == "replaced":
        path.rename(path.with_suffix(".old"))
    store.messages.append({"thread_id": thread, "role": "user",
                           "content": "x" * (256 * 1024) if origin == "large" else "first",
                           "metadata": {"gateway_request_id": "first-request"}})
    with ledger.connection() as conn:
        ready = ledger.append_index_ready(conn, thread)
        assert ready == (origin == "verified_empty")
        assert ledger.matches(conn, thread, role="user", request_id="first-request",
                              channel_message_id="", assistant_part_id="") == ready
    if ready:
        assert request_context._verified_history_progress(store, thread)[0]["index_ready"] is True


def test_live_wal_checkpoint_keeps_original_read_snapshot(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass
    with closing(sqlite3.connect(ledger.path)) as writer:
        writer.execute("INSERT INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)",
                       ("one", "thread", "request", 1, 0, "{}"))
        writer.commit()
        original = sqlite_pool.open_budgeted_sqlite
        before = ledger.path.stat()

        def checkpoint(*args, **kwargs):
            conn = original(*args, **kwargs)
            assert writer.execute("PRAGMA wal_checkpoint(FULL)").fetchone()[0] == 0
            return conn

        monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", checkpoint)
        assert request_context._ledger_read_state(ledger.path, "thread") == (True, None)
        after = ledger.path.stat()
        assert before.st_ino == after.st_ino
        assert before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size


def _drive_history_coverage(probe, *, waiting_errors):
    deadline = time.monotonic() + 5
    report = probe()
    while report["status"] != "ready":
        assert report["status"] in {"queued", "backoff"}, report
        assert report["error_code"] in waiting_errors, report
        assert report["covered_revision"] is None, report
        assert time.monotonic() < deadline, report
        if request_context.maintain_gateway_history_repairs() == 0:
            time.sleep(0.02)
        report = probe()
    return report


def test_safe_inode_immutable_to_wal_race_requeues_before_retry(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread_id = store.threads.create().thread_id
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass
    wal = ledger.path.with_name(ledger.path.name + "-wal")
    assert not wal.exists()
    before = ledger.path.stat()
    original = sqlite_pool.open_budgeted_sqlite
    writer = None
    injection_lock = threading.Lock()

    def publish(*args, **kwargs):
        nonlocal writer
        conn = original(*args, **kwargs)
        if args[0] == ledger.path:
            with injection_lock:
                if writer is None:
                    # maintain 可能在独立维护线程进入；返回后才由测试主线程释放连接。
                    writer = sqlite3.connect(ledger.path, check_same_thread=False)
                    writer.execute("INSERT INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)",
                                   ("foreign", "foreign", "request", 1, 0, "{}"))
                    writer.commit()
        return conn

    def probe():
        return request_context.history_repair_status(store, thread_id, required_revision=[None, None])

    assert request_context._schedule_history_repair(store, thread_id)
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", publish)
    try:
        deadline = time.monotonic() + 5
        while writer is None:
            report = probe()
            assert report["status"] == "queued" and report["covered_revision"] is None, report
            assert time.monotonic() < deadline, report
            if request_context.maintain_gateway_history_repairs() == 0:
                time.sleep(0.02)
        report = probe()
        assert report["status"] in {"queued", "backoff"}, report
        assert report["error_code"] == "GATEWAY_HISTORY_LEDGER_VERSION_BUSY", report
        assert report["thread_id"] == thread_id and report["required_revision"] == [None, None]
        assert report["covered_revision"] is None and wal.is_file()
        after = ledger.path.stat()
        assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
        assert writer.execute("SELECT source FROM repairs WHERE thread='foreign'").fetchall() == [("foreign",)]
        assert writer.execute("SELECT 1 FROM coverage WHERE thread=?", (thread_id,)).fetchone() is None
    finally:
        if writer is not None:
            writer.close()
        monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", original)

    report = _drive_history_coverage(probe, waiting_errors={"GATEWAY_HISTORY_LEDGER_VERSION_BUSY"})
    assert report["thread_id"] == thread_id
    assert report["required_revision"] == report["covered_revision"] == [None, None]


def test_regular_file_replacement_never_returns_coverage(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "original")
    ledger = GatewayHistoryLedger(store)
    replacement = GatewayHistoryLedger(ConversationStore(tmp_path / "replacement"))
    with ledger.connection(), replacement.connection():
        pass
    original = sqlite_pool.open_budgeted_sqlite

    def replace(*args, **kwargs):
        conn = original(*args, **kwargs)
        os.replace(replacement.path, ledger.path)
        return conn

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", replace)
    with pytest.raises(DataCorruptionError, match="GATEWAY_HISTORY_LEDGER_REPLACED"):
        request_context._ledger_read_state(ledger.path, "thread")


def _append(store, thread_id, text):
    store.messages.append({"thread_id": thread_id, "role": "user", "content": text})


def test_repair_preparation_reports_only_exact_committed_revision(tmp_path):
    store = ConversationStore(tmp_path)
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    _append(store, thread_id, "已存在的用户消息")
    revision = store.messages.history_revision(thread_id)
    conversation = SimpleNamespace(thread_id=thread_id, history_revision=revision)
    with pytest.raises(GatewayHistoryPreparationPending) as pending:
        request_history.verify_gateway_history_preparation(agent, {"id": "original"}, conversation)
    assert pending.value.progress["required_revision"][1] == list(revision[1])

    _drive_history_coverage(
        lambda: request_context.history_repair_status(store, thread_id, required_revision=revision),
        waiting_errors=_HISTORY_WAIT_ERRORS,
    )
    proof = request_history.verify_gateway_history_preparation(agent, {"id": "original"}, conversation)
    assert proof["status"] == "ready"
    assert proof["required_revision"] == proof["covered_revision"] == [None, list(revision[1])]
    reopened = ConversationStore(tmp_path)
    assert request_context.history_repair_status(reopened, thread_id, required_revision=revision)["status"] == "ready"
    with GatewayHistoryLedger(store).connection() as conn:
        conn.execute("UPDATE coverage SET cursor = 0 WHERE thread=?", (thread_id,))
    assert request_context.history_repair_status(reopened, thread_id, required_revision=revision)["status"] != "ready"

    _append(store, thread_id, "索引尚未覆盖的用户消息")
    assert request_context.history_repair_status(reopened, thread_id, required_revision=revision)["status"] != "ready"
    with pytest.raises(GatewayHistoryPreparationPending):
        request_history.verify_gateway_history_preparation(agent, {"id": "original"}, conversation)
    request_context.maintain_gateway_history_repairs()


def test_post_migration_same_owner_threads_read_history_concurrently(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    first, second = [store.threads.create().thread_id for _ in range(2)]
    for thread_id in (first, second):
        _append(store, thread_id, thread_id)
    revisions = {thread_id: json.loads(json.dumps(store.messages.history_revision(thread_id)))
                 for thread_id in (first, second)}
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass
    entered, second_read, release = (threading.Event() for _ in range(3))
    snapshot = GatewayHistoryLedger._snapshot

    def interleave(self, thread_id):
        observed = snapshot(self, thread_id)
        if thread_id == first and not entered.is_set():
            entered.set()
            assert release.wait(20)
        if thread_id == second and not second_read.is_set():
            assert entered.is_set() and not release.is_set()
            second_read.set()
        return observed

    def drive_first():
        deadline = time.monotonic() + 10
        while not (entered.is_set() or release.is_set()) and time.monotonic() < deadline:
            if request_context.maintain_gateway_history_repairs(limit=1) == 0:
                release.wait(0.02)

    monkeypatch.setattr(GatewayHistoryLedger, "_snapshot", interleave)
    assert request_context._schedule_history_repair(store, first)
    worker = threading.Thread(target=drive_first)
    worker.start()
    try:
        assert entered.wait(10), request_context.history_repair_status(store, first)
        # 先停住首线程的原快照，第二线程此时才有登记资格。
        assert request_context.history_repair_status(store, first)["status"] == "running"
        assert not second_read.is_set()
        assert request_context._schedule_history_repair(store, second)
        deadline = time.monotonic() + 10
        while not second_read.wait(0.02):
            assert time.monotonic() < deadline, (
                "second snapshot did not complete while first was held",
                request_context.history_repair_status(store, second),
            )
            request_context.maintain_gateway_history_repairs(limit=1)
        assert not release.is_set()
        assert request_context.history_repair_status(store, first)["status"] == "running"
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    deadline = time.monotonic() + 5
    while True:
        proofs = {thread_id: request_context.history_repair_status(store, thread_id, required_revision=revision)
                  for thread_id, revision in revisions.items()}
        if all(proof["status"] == "ready" for proof in proofs.values()):
            break
        for proof in proofs.values():
            if proof["status"] != "ready":
                assert proof["status"] in {"queued", "backoff"} and proof["covered_revision"] is None, proof
        assert time.monotonic() < deadline, proofs
        if request_context.maintain_gateway_history_repairs() == 0:
            time.sleep(0.02)
    for thread_id, revision in revisions.items():
        assert proofs[thread_id]["required_revision"] == proofs[thread_id]["covered_revision"] == revision
        recorded = request_context._ledger_read_state(ledger.path, thread_id, include_revision=True)[2]
        assert json.loads(recorded) == revision


def test_legacy_owner_migration_stays_single_flight_across_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_SLICE_SECONDS", 2)
    store = ConversationStore(tmp_path)
    first, second = [store.threads.create().thread_id for _ in range(2)]
    for thread in (first, second):
        request_history._queue_gateway_conversation_repair(
            SimpleNamespace(conversation_store=store), {}, SimpleNamespace(thread_id=thread),
            request_id=thread, role="assistant", content=thread,
        )
    discover = request_history.legacy_repair_page
    entered, release = threading.Event(), threading.Event()
    calls = []

    def interleave(*args, **kwargs):
        calls.append(args[0])
        entered.set()
        assert release.wait(5)
        return discover(*args, **kwargs)

    monkeypatch.setattr(request_history, "legacy_repair_page", interleave)
    assert request_context._schedule_history_repair(store, first)
    worker = threading.Thread(target=request_context.maintain_gateway_history_repairs)
    worker.start()
    try:
        assert entered.wait(5)
        assert request_context._schedule_history_repair(store, second)
        assert request_context.maintain_gateway_history_repairs() >= 1
        assert request_context.history_repair_status(store, second)["error_code"] in {
            "BlockingIOError", "SQLITE_BUSY", "GATEWAY_HISTORY_LEDGER_VERSION_BUSY"}
        assert len(calls) == 1
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    deadline = time.monotonic() + 5
    while not all(request_context.history_repair_status(store, thread)["status"] == "ready" for thread in (first, second)):
        assert time.monotonic() < deadline
        request_context.maintain_gateway_history_repairs()
        time.sleep(0.02)
    assert len(calls) == 1
    for thread in (first, second):
        rows = store.messages.recent(thread)
        assert [row.content for row in rows] == [thread]


def test_bad_ledger_exposes_specific_hard_failure(tmp_path):
    store = ConversationStore(tmp_path)
    thread_id = store.threads.create().thread_id
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass
    with closing(sqlite3.connect(ledger.path)) as writer:
        writer.execute("DROP TABLE repairs")
        writer.commit()
    assert request_context._schedule_history_repair(store, thread_id)
    request_context.maintain_gateway_history_repairs()
    report = request_context.history_repair_status(store, thread_id)
    assert report["status"] == "failed"
    assert report["error_code"] == "GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING"
    assert not request_context._schedule_history_repair(store, thread_id)
    with pytest.raises(DataCorruptionError, match="GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING"):
        with ledger.connection():
            pass
    with closing(sqlite3.connect(ledger.path)) as reader:
        assert reader.execute("SELECT name FROM sqlite_schema WHERE name='repairs'").fetchone() is None


def test_waiter_restarts_from_frozen_cold_owner_and_requires_actual_coverage(tmp_path):
    from dataclasses import asdict

    from agent_py_agent.agent.gateway_parts.owner_conversation_store import owner_conversation_store
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        home_paths_with_owner,
        resolve_owner_home,
    )

    home = tmp_path / "home"
    def host():
        return SimpleNamespace(root=tmp_path, home_paths=home_paths(home),
                               config=AgentConfig(gateway_workspace="gateway", my_agent_home=str(home)))
    control = host()
    paths = gateway_paths(control)
    owner = OwnerIdentity.provider_user("feishu", "original")
    scoped = home_paths_with_owner(control.home_paths, resolve_owner_home(home, owner))
    cold = owner_conversation_store(control, scoped, initialize=False)
    store = ConversationStore(cold.storage.root)
    thread = store.threads.create().thread_id
    _append(store, thread, "线程原文")
    required = [None, list(store.messages.history_revision(thread)[1])]
    payload = {
        "id": "original-request",
        "status": "pending",
        REQUEST_OWNER_KEY: asdict(owner),
        "history_preparation_episode": {
            "schema_version": "gateway_history_preparation_episode.v1",
            "request_id": "original-request",
            "status": "waiting",
            "thread_id": thread,
            "wait_generation": 2,
            "episode_id": "wait-episode",
            "required_revision": required,
        },
    }

    owner_id = resolve_owner_home(home, owner).owner_id

    def bound_probe():
        # 每次都用无业务 Agent 的新控制面读取同一份等待记录。
        restarted = host()
        result = request_context.waiting_history_preparation_proof(paths, payload, agent=restarted)
        assert result["thread_id"] == thread and result["wait_generation"] == 2, result
        assert result["owner_id"] == owner_id and result["episode_id"] == "wait-episode", result
        assert result["waiting_required_revision"] == required, result
        return result

    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    for _ in range(2):
        unready = bound_probe()
        assert unready["status"] == "queued" and unready["covered_revision"] is None, unready
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before

    proof = _drive_history_coverage(bound_probe, waiting_errors=_HISTORY_WAIT_ERRORS)
    assert proof["required_revision"] == proof["covered_revision"] == required
    assert len(proof["coverage_watermark"]) == 64
    ledger = GatewayHistoryLedger(store)
    assert json.loads(request_context._ledger_read_state(ledger.path, thread, include_revision=True)[2]) == required

    _append(store, thread, "后来加入的原文")
    later_revision = json.loads(json.dumps(store.messages.history_revision(thread)))
    assert later_revision != required
    unready = bound_probe()
    assert unready["status"] == "queued" and unready["covered_revision"] is None, unready
    changed = _drive_history_coverage(bound_probe, waiting_errors=_HISTORY_WAIT_ERRORS)
    assert changed["required_revision"] == changed["covered_revision"] == later_revision
    assert changed["coverage_watermark"] != proof["coverage_watermark"]
    assert json.loads(request_context._ledger_read_state(ledger.path, thread, include_revision=True)[2]) == changed["covered_revision"]

    payload["conversation_claim"] = {
        "schema_version": "gateway_conversation_claim.v1",
        "request_id": "original-request",
        "thread_id": "foreign-thread",
    }
    invalid = request_context.waiting_history_preparation_proof(paths, payload, agent=control)
    assert invalid == {"status": "unknown", "error_code": "GATEWAY_HISTORY_WAIT_THREAD_INVALID"}


def test_wait_registration_notifies_when_repair_already_finished(tmp_path):
    store = ConversationStore(tmp_path)
    thread_id = store.threads.create().thread_id
    _append(store, thread_id, "等待发表前已有原文")
    assert request_context._schedule_history_repair(store, thread_id)
    # 单轮维护只证明消耗了切片。监听者必须晚于同一线程的修订覆盖提交。
    revision = json.loads(json.dumps(store.messages.history_revision(thread_id)))
    committed = _drive_history_coverage(
        lambda: request_context.history_repair_status(store, thread_id, required_revision=revision),
        waiting_errors=_HISTORY_WAIT_ERRORS,
    )
    assert committed["covered_revision"] == revision
    notifications = []
    unregister = request_context.register_history_repair_waker(lambda: notifications.append(threading.get_ident()))
    try:
        ready = request_context.register_waiting_history_repair(store, thread_id, required_revision=[None, None])
        assert ready["status"] == "ready", ready
        assert ready["required_revision"] == ready["covered_revision"] == revision
        # 其他维护线程的全局通知不能替代本次注册的同步唤醒。
        assert threading.get_ident() in notifications
    finally:
        unregister()
