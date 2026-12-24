"""SQLite 的最后连接退场不是换库；验证失败的回合只能从原请求继续。"""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_context as history
from agent_py_agent.agent.gateway_parts import request_history, request_worker
from agent_py_agent.agent.gateway_parts.history_ledger import (
    GatewayHistoryLedger,
    HistoryLedgerChanged,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    bind_request_owner,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.gateway_loops import _GatewayHistoryWaitSweep


def _ledger(store):
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass
    return ledger


@contextmanager
def _reopen_wal(monkeypatch, path, *, once=False):
    """两次成员核验之间，让真正的 SQLite 关闭最后一个连接、删除并重建侧文件。"""
    wal, shm = (Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
    original = sqlite_pool.open_budgeted_sqlite
    main = path.stat()
    attempts = []

    def connect():
        db = sqlite3.connect(path)
        db.execute("SELECT 1 FROM repairs LIMIT 1").fetchone()
        return db

    writer = connect()

    def reopen(db_path, *args, **kwargs):
        nonlocal writer
        if db_path == path and kwargs.get("uri"):
            attempts.append(kwargs["timeout"])
            if not once or len(attempts) == 1:
                # 保留旧文件描述符到新副本出现，避免文件系统立刻复用旧 inode。
                with wal.open("rb") as old_wal, shm.open("rb") as old_shm:
                    writer.close()
                    assert not wal.exists() and not shm.exists()
                    writer = connect()
                    assert not os.path.samestat(os.fstat(old_wal.fileno()), wal.stat())
                    assert not os.path.samestat(os.fstat(old_shm.fileno()), shm.stat())
                assert os.path.samestat(main, path.stat())
        return original(db_path, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_pool, "open_budgeted_sqlite", reopen)
            yield attempts
    finally:
        writer.close()


def test_recreated_pair_reopens_a_fresh_snapshot_with_one_shared_budget(tmp_path, monkeypatch):
    ledger = _ledger(ConversationStore(tmp_path))
    with _reopen_wal(monkeypatch, ledger.path, once=True) as attempts:
        # 固定单调钟增量，只测预算是否被重置，不把机器调度延迟当成业务故障。
        ticks = iter(i / 1000 for i in range(20))
        monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        assert history._ledger_read_state(ledger.path, "thread") == (False, None)
        assert len(attempts) == 2
        assert 0 < attempts[1] < attempts[0] <= history._LEDGER_READ_TIMEOUT_SECONDS


def test_continuous_recreation_has_bounded_attempts_and_drops_all_snapshots(tmp_path, monkeypatch):
    ledger = _ledger(ConversationStore(tmp_path))
    with _reopen_wal(monkeypatch, ledger.path) as attempts:
        with pytest.raises(HistoryLedgerChanged):
            history._ledger_read_state(ledger.path, "thread", include_revision=True)
        assert 1 <= len(attempts) <= 3


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
@pytest.mark.parametrize("member", ["directory", "multiple_links"])
def test_only_regular_private_members_can_be_retried(tmp_path, suffix, member):
    path = tmp_path / "ledger.sqlite"
    path.touch()
    target = Path(str(path) + suffix)
    if member == "directory":
        if not suffix:
            path.unlink()
        target.mkdir()
    else:
        target.touch()
        os.link(target, tmp_path / "other-name")
    with pytest.raises(DataCorruptionError, match="GATEWAY_HISTORY_LEDGER_UNSAFE"):
        history._ledger_read_state(path, "thread")


def test_replaced_main_is_not_a_retry_or_a_new_source_of_authority(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "one")
    thread = store.threads.create().thread_id
    ledger = _ledger(store)
    replacement = _ledger(ConversationStore(tmp_path / "two"))
    original = sqlite_pool.open_budgeted_sqlite

    def replace(path, *args, **kwargs):
        conn = original(path, *args, **kwargs)
        if path == ledger.path:
            os.replace(replacement.path, path)
        return conn

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", replace)
    progress = history._repair_gateway_history(
        store, thread, [], revision=store.messages.history_revision(thread),
        purpose=history.HistoryReadPurpose.PRE_EXECUTION,
    )
    assert progress["error_code"] == "GATEWAY_HISTORY_LEDGER_REPLACED"
    assert not progress["verified_read_only"] and not progress["history_repair_enqueued"]


def test_reverification_when_repair_queue_full_never_admits_or_loses_the_turn(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread = store.threads.create().thread_id
    ledger = _ledger(store)
    revision = store.messages.history_revision(thread)
    with _reopen_wal(monkeypatch, ledger.path):
        monkeypatch.setattr(history, "_HISTORY_REPAIR_LIMIT", 0)
        with pytest.raises(GatewayHistoryPreparationPending) as deferred:
            request_history.verify_gateway_history_preparation(
                SimpleNamespace(conversation_store=store), {"id": "same-request"},
                SimpleNamespace(thread_id=thread, history_revision=revision),
            )
    assert deferred.value.retryable and deferred.value.request_id == "same-request"
    assert deferred.value.progress["history_repair_cause"] == HistoryLedgerChanged.error_code
    assert not deferred.value.progress["history_repair_enqueued"]


@contextmanager
def _reopen_runtime_ledger(monkeypatch, ledger):
    """runtime.db 托管账本下，在验证与后台修复边界复现 HistoryLedgerChanged。"""
    attempts = []
    original_read = GatewayHistoryLedger.read_thread_state
    original_conn = GatewayHistoryLedger.connection

    def fail_read(self, thread_id, *args, **kwargs):
        if self.path == ledger.path:
            attempts.append(thread_id)
            raise HistoryLedgerChanged("history WAL/SHM reopened during verification")
        return original_read(self, thread_id, *args, **kwargs)

    @contextmanager
    def fail_conn(self, *args, **kwargs):
        if self.path == ledger.path:
            attempts.append(kwargs.get("repair_thread", ""))
            raise HistoryLedgerChanged("history WAL/SHM reopened during verification")
        with original_conn(self, *args, **kwargs) as conn:
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(GatewayHistoryLedger, "read_thread_state", fail_read)
        patch.setattr(GatewayHistoryLedger, "connection", fail_conn)
        yield attempts


@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_turn_waits_for_repair_then_resumes_once_under_original_owner(tmp_path, monkeypatch, channel):
    monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", history._HistoryRepairQueue())
    home = tmp_path / "home"
    config = AgentConfig(my_agent_home=str(home), model_backend="echo", enable_plugins=False,
                         gateway_per_user_owner_scoping=True)
    base = SimpleAgent(config, resolve_owner_home(home, OwnerIdentity.local_main()).home_dir)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    user = "fixture-user"
    owner = OwnerIdentity.local_main() if channel == "chat" else OwnerIdentity.provider_user("feishu", user)
    spec = {"channel": channel, "channel_user_id": user, "canonical_user_id": user,
            "channel_conversation_id": "synthetic-room"}
    payload = bind_request_owner(base, {
        "id": "gwreq-original", "kind": "ask", "status": "pending", "prompt": "合成回合",
        "created_at": time.time() - 90, "history_preparation_first_deferred_at": time.time() - 60,
        "user_id": user, "conversation": spec, "metadata": {"channel": channel, "channel_chat_type": "p2p"},
    })
    assert payload[REQUEST_OWNER_KEY] == asdict(owner)
    agent = request_worker._resolve_request_agent(base, payload)
    agent.backend = get_backend("echo", agent.config)
    store = agent.conversation_store
    thread = store.threads.get_or_create(dict(spec, owner_id=agent.home_paths.owner_id)).thread_id
    store.messages.append({"thread_id": thread, "role": "assistant", "content": "原有正文"})
    ledger = _ledger(store)
    pending = paths.inbox / "gwreq-original.json"
    terminal = paths.terminal / pending.name
    write_json_file_atomic(pending, payload)
    first = claim_request(paths, pending)
    calls = []
    run = agent.run

    def observed_run(*args, **kwargs):
        calls.append([row.role for row in store.messages.recent(thread, limit=10)])
        return run(*args, **kwargs)

    monkeypatch.setattr(agent, "run", observed_run)

    def process(claim):
        assert request_worker._process_claimed_gateway_request_path(
            base, paths, claim.path, "test-worker", claim=claim)

    block = _reopen_runtime_ledger(monkeypatch, ledger) if ledger.uses_runtime_db else _reopen_wal(monkeypatch, ledger.path)
    with block as attempts:
        with monkeypatch.context() as patch:
            if channel == "feishu":
                # 已满时不能挤掉别人的作业；由耐久等待记录在下一片重新通知。
                patch.setattr(history, "_HISTORY_REPAIR_LIMIT", 0)
            process(first)
        waiting = read_json_file(pending)
        assert attempts and not terminal.exists()
        assert waiting["id"] == first.request_id and waiting[REQUEST_OWNER_KEY] == asdict(owner)
        episode = waiting["history_preparation_episode"]
        assert episode["thread_id"] == thread and episode["status"] == "waiting"
        assert episode["error_code"] == HistoryLedgerChanged.error_code
        assert claim_request(paths, pending) is None
        _GatewayHistoryWaitSweep().step(paths, base)
        assert history.maintain_gateway_history_repairs() >= 1
        blocked = history.history_repair_status(store, thread)
        assert blocked["status"] in {"queued", "backoff"} and not blocked["covered_revision"]
        assert blocked["error_code"] == HistoryLedgerChanged.error_code
        assert not calls and [r.role for r in store.messages.recent(thread, limit=10)] == ["assistant"]
    deadline = time.monotonic() + 10
    while history.history_repair_status(store, thread)["status"] != "ready":
        assert time.monotonic() < deadline
        if not history.maintain_gateway_history_repairs():
            time.sleep(0.02)
    _GatewayHistoryWaitSweep().step(paths, base)
    second = claim_request(paths, pending)
    assert second and second.request_id == first.request_id and second.lease_epoch == first.lease_epoch + 1
    process(second)
    assert read_json_file(terminal)["terminal_response"]["ok"]
    assert calls == [["assistant", "user"]]
    assert [r.role for r in store.messages.recent(thread, limit=10)] == ["assistant", "user", "assistant"]
    assert not pending.exists() and not second.path.exists()


@pytest.mark.parametrize("code,deny", [
    ("GATEWAY_HISTORY_LEDGER_REPLACED", True),
    ("GATEWAY_HISTORY_LEDGER_UNSAFE", True),
    ("GATEWAY_HISTORY_REPAIR_STALLED", False),
    (HistoryLedgerChanged.error_code, False),
])
def test_only_current_parked_identity_failure_survives_fresh_ready_store(tmp_path, code, deny):
    store = ConversationStore(tmp_path)
    thread = store.threads.create().thread_id
    episode = {"schema_version": "gateway_history_preparation_episode.v1", "status": "active",
               "request_id": "original", "episode_id": "episode", "thread_id": thread,
               "wait_generation": 1,
               "last_observation": {"status": "failed", "wait_generation": 1, "error_code": code}}
    ctx = SimpleNamespace(agent=SimpleNamespace(conversation_store=store), request_id="original",
                          request_payload={"history_preparation_episode": episode})
    assert history.history_repair_status(store, thread)["status"] == "ready"
    assert request_worker._parked_history_failure(ctx) == (code if deny else None)
    episode["wait_generation"] = 2
    assert request_worker._parked_history_failure(ctx) is None
    ctx.request_id = "other"
    episode["wait_generation"] = 1
    assert request_worker._parked_history_failure(ctx) is None
    assert history.history_repair_status(store, thread)["status"] == "ready"
