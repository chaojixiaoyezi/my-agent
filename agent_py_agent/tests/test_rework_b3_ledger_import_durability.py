"""Opus P1-3: 校验 GatewayHistoryLedger 仅在导入 message_repairs 并随后 unlink 时使用 synchronous=FULL。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts import request_context, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope


def test_legacy_import_commit_runs_full_before_unlink(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create().thread_id
    repair_dir = Path(store.storage.root) / "message_repairs"
    repair_dir.mkdir(parents=True, exist_ok=True)
    repair_file = repair_dir / "req-1-assistant.json"
    repair_file.write_text(
        json.dumps(
            {
                "thread_id": thread,
                "role": "assistant",
                "content": "recovered reply",
                "channel_message_id": "",
                "metadata": {"gateway_request_id": "req-1", "assistant_part_id": "final"},
            }
        ),
        encoding="utf-8",
    )

    observed_sync_at_unlink: list[int] = []
    ledger = GatewayHistoryLedger(store)
    orig_unlink = Path.unlink

    def spy_unlink(self: Path, *args, **kwargs):
        if self == repair_file:
            # 此时修复导入事务已提交，检查刚提交导入的连接是否处于 synchronous=FULL (2)。
            observed_sync_at_unlink.append(active_sync[-1])
        return orig_unlink(self, *args, **kwargs)

    active_sync: list[int] = []
    orig_import = GatewayHistoryLedger.import_repair

    def spy_import(self, conn, source, payload, queued):
        active_sync.append(conn.execute("PRAGMA synchronous").fetchone()[0])
        return orig_import(self, conn, source, payload, queued)

    monkeypatch.setattr(GatewayHistoryLedger, "import_repair", spy_import)
    monkeypatch.setattr(Path, "unlink", spy_unlink)

    errors: list[dict] = []
    progress: dict[str, object] = {}
    request_history._repair_gateway_conversation_messages(
        store, thread, errors, progress=progress, migrate_only=True
    )
    assert not errors
    assert observed_sync_at_unlink == [2]
    assert not repair_file.exists()
    with ledger.read_connection() as conn:
        assert conn is not None
        row = conn.execute("SELECT source, thread, request FROM repairs WHERE source=?", (repair_file.name,)).fetchone()
        assert row == (repair_file.name, thread, "req-1")


def test_catch_up_history_index_uses_full_when_legacy_not_verified(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create().thread_id
    repair_dir = Path(store.storage.root) / "message_repairs"
    repair_dir.mkdir(parents=True, exist_ok=True)
    repair_file = repair_dir / "req-ctx-assistant.json"
    repair_file.write_text(
        json.dumps(
            {
                "thread_id": thread,
                "role": "assistant",
                "content": "ctx recovered reply",
                "channel_message_id": "",
                "metadata": {"gateway_request_id": "req-ctx", "assistant_part_id": "final"},
            }
        ),
        encoding="utf-8",
    )

    observed_sync: list[int] = []
    orig_import = GatewayHistoryLedger.import_repair

    def spy_import(self, conn, source, payload, queued):
        observed_sync.append(conn.execute("PRAGMA synchronous").fetchone()[0])
        return orig_import(self, conn, source, payload, queued)

    monkeypatch.setattr(GatewayHistoryLedger, "import_repair", spy_import)

    progress = request_context._catch_up_history_index(store, thread)
    assert not progress.get("repair_error")
    assert observed_sync == [2]
    assert not repair_file.exists()
    assert [m.content for m in store.messages.recent(thread)] == ["ctx recovered reply"]


def test_regular_ledger_transactions_stay_normal(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    with ledger.connection(read_only=True, durable=True) as ro_conn:
        assert ro_conn is not None
        assert ro_conn.execute("PRAGMA query_only").fetchone()[0] == 1


def test_scope_cached_connection_does_not_leak_full(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    ledger = GatewayHistoryLedger(store)
    with sqlite_connection_scope(True):
        with ledger.connection() as conn_init:
            assert conn_init.execute("PRAGMA synchronous").fetchone()[0] == 1
        with ledger.connection(durable=True) as conn_full:
            assert conn_full.execute("PRAGMA synchronous").fetchone()[0] == 2
        with ledger.connection() as conn_normal:
            assert conn_normal.execute("PRAGMA synchronous").fetchone()[0] == 1
