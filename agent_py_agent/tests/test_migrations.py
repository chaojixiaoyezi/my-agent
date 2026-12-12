"""审计 #10 修复真测:版本化迁移在"已有数据的老库"上安全加列、幂等、失败整批回滚。

真起 SQLite(+ 可用时真 PostgreSQL):模拟已上线客户库,迁移加列不丢老数据、重复 apply no-op、
某步失败整事务回滚(连前面成功的也不记版本/不留半成品 DDL)。
"""

from __future__ import annotations

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

pytest.importorskip("sqlalchemy")
from sqlalchemy import create_engine, event, inspect, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError  # noqa: E402

from agent_py_agent.agent.ingress_queue import IngressQueue  # noqa: E402
from agent_py_agent.agent.migrations import Migration, MigrationError, MigrationRunner  # noqa: E402
from agent_py_agent.agent.runtime_schema import (  # noqa: E402
    apply_runtime_migrations,
    require_runtime_schema_current,
)
from agent_py_agent.agent.storage_backend import StorageBackend  # noqa: E402


def _add_tenant(conn) -> None:
    conn.execute(text("ALTER TABLE items ADD COLUMN tenant TEXT NOT NULL DEFAULT 'default'"))


def test_migration_adds_column_to_existing_db_without_data_loss(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "m.db")
    with db.begin() as conn:  # 老库:已有表 + 数据(模拟已上线客户)
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO items (id, name) VALUES (1, 'alice')"))
    runner = MigrationRunner(db, [Migration(1, "add_tenant", _add_tenant)])
    assert len(runner.apply_pending()) == 1
    with db.connect() as conn:
        rows = conn.execute(text("SELECT id, name, tenant FROM items")).fetchall()
    assert [tuple(r) for r in rows] == [(1, "alice", "default")]  # 老数据保留 + 新列有默认值
    assert runner.apply_pending() == []  # 幂等:再 apply → no-op
    assert runner.applied_versions() == [1]


def test_failed_migration_rolls_back_whole_batch(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "m.db")
    with db.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))

    def good(conn) -> None:
        conn.execute(text("ALTER TABLE t ADD COLUMN a TEXT"))

    def bad(conn) -> None:
        conn.execute(text("ALTER TABLE t ADD COLUMN a TEXT"))  # 重复加列 → 报错

    runner = MigrationRunner(db, [Migration(1, "good", good), Migration(2, "bad", bad)])
    with pytest.raises(MigrationError):
        runner.apply_pending()
    assert runner.applied_versions() == []  # 单事务:连版本 1 也没记录
    with db.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(t)")).fetchall()]
    assert "a" not in cols  # 列 a 也被回滚,无半成品 DDL


def test_duplicate_version_rejected(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "m.db")
    with pytest.raises(MigrationError):
        MigrationRunner(db, [Migration(1, "x", _add_tenant), Migration(1, "y", _add_tenant)])


def test_pending_read_only_does_not_create_version_table(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "m.db")
    runner = MigrationRunner(db, [Migration(1, "x", lambda _conn: None)])
    assert [item.version for item in runner.pending_read_only()] == [1]
    assert "schema_migrations" not in inspect(db.engine).get_table_names()


def test_require_current_fails_until_migrations_are_applied(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "m.db")
    runner = MigrationRunner(db, [Migration(1, "x", lambda _conn: None)])
    with pytest.raises(MigrationError, match="schema 未升级"):
        runner.require_current()
    runner.apply_pending()
    runner.require_current()


def test_migration_on_real_postgres() -> None:
    url = os.environ.get("TEST_POSTGRES_URL", "postgresql+psycopg://localhost:5432/postgres")
    try:
        db = StorageBackend(url)
        with db.connect() as conn:
            conn.execute(text("SELECT 1"))
    except (OperationalError, InterfaceError) as exc:
        pytest.skip(f"无可用 PostgreSQL 做真测: {type(exc).__name__}")
    tbl = "test_mig_items_tier0"
    with db.begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {tbl}"))
        conn.execute(text(f"CREATE TABLE {tbl} (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text(f"INSERT INTO {tbl} (id, name) VALUES (1, 'bob')"))

    def add_col(conn) -> None:
        conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN tenant TEXT NOT NULL DEFAULT 'default'"))

    try:
        runner = MigrationRunner(db, [Migration(1, "add_tenant", add_col)])
        assert len(runner.apply_pending()) == 1  # PG 路径走 pg_advisory_xact_lock
        with db.connect() as conn:
            row = conn.execute(text(f"SELECT name, tenant FROM {tbl} WHERE id=1")).fetchone()
        assert tuple(row) == ("bob", "default")  # 老数据保留 + 默认值
        assert runner.apply_pending() == []  # 幂等
    finally:
        with db.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {tbl}"))
            conn.execute(text("DROP TABLE IF EXISTS schema_migrations"))
        db.dispose()


@pytest.fixture
def singleton_pg():
    url = os.environ.get("ASTRA_TEST_POSTGRES_URL") or os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("需要 PostgreSQL 真测 URL")
    admin = create_engine(url)
    schema = f"b14_migrate_{uuid.uuid4().hex}"
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    scoped = make_url(url).update_query_dict({
        "options": f"-csearch_path={schema} -cstatement_timeout=10000",
    }).render_as_string(hide_password=False)
    primary = StorageBackend(scoped, pool_size=1, max_overflow=0)
    secondary = StorageBackend(scoped, pool_size=1, max_overflow=0)
    try:
        yield primary, secondary
    finally:
        primary.dispose()
        secondary.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def test_runtime_online_schema_uses_one_pooled_connection(singleton_pg):
    primary, _ = singleton_pg
    applied = apply_runtime_migrations(primary)
    assert applied and any(not item.transactional for item in applied)
    require_runtime_schema_current(primary)
    assert apply_runtime_migrations(primary) == []
    assert primary.scalar(
        "SELECT indisvalid FROM pg_index WHERE indexrelid='ux_ingress_claim_token'::regclass"
    )


def test_pg_online_migrations_serialize_and_recheck_versions(singleton_pg):
    primary, secondary = singleton_pg
    paused, release, follower_at_lock = Event(), Event(), Event()
    sessions = []

    def first(conn):
        sessions.append(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        conn.execute(text("CREATE TABLE online_items (id INTEGER PRIMARY KEY, value INTEGER)"))
        paused.set()
        assert release.wait(8)

    def concurrent_index(conn):
        sessions.append(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        conn.execute(text("CREATE INDEX CONCURRENTLY ix_online_value ON online_items(value)"))

    def observe_lock(conn, cursor, statement, params, context, many):
        if "pg_try_advisory_lock(" in statement:
            follower_at_lock.set()

    event.listen(secondary.engine, "before_cursor_execute", observe_lock)
    migrations = [Migration(1, "first", first), Migration(2, "online", concurrent_index, transactional=False)]
    with ThreadPoolExecutor(max_workers=2) as workers:
        lead = workers.submit(MigrationRunner(primary, migrations).apply_pending)
        try:
            assert paused.wait(5)
            follow = workers.submit(MigrationRunner(secondary, migrations).apply_pending)
            assert follower_at_lock.wait(5)
            assert not follow.done()
        finally:
            release.set()
        assert [item.version for item in lead.result(timeout=10)] == [1, 2]
        assert follow.result(timeout=10) == []
    assert len(sessions) == 2 and len(set(sessions)) == 1


def test_pg_online_failure_releases_lock_and_retries_missing_version(singleton_pg):
    primary, secondary = singleton_pg
    should_fail = True

    def table(conn):
        conn.execute(text("CREATE TABLE retry_items (id INTEGER PRIMARY KEY)"))

    def index(conn):
        conn.execute(text("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_retry_items ON retry_items(id)"))
        if should_fail:
            conn.execute(text("SELECT 1 / 0"))

    migrations = [Migration(1, "table", table), Migration(2, "index", index, transactional=False)]
    first = MigrationRunner(primary, migrations)
    with pytest.raises(MigrationError, match="未登记版本") as failure:
        first.apply_pending()
    assert failure.value.detail["version"] == 2
    assert first.applied_versions() == [1]
    assert primary.scalar("SELECT to_regclass('ix_retry_items') IS NOT NULL")
    assert primary.scalar("SHOW transaction_isolation") == "read committed"
    should_fail = False
    assert [item.version for item in MigrationRunner(secondary, migrations).apply_pending()] == [2]
    assert first.applied_versions() == [1, 2]


@pytest.mark.parametrize("backend_name", ["sqlite", "postgresql"])
def test_outbox_keeps_original_receipt_when_sender_claim_changes(backend_name, request, tmp_path):
    backend = (
        request.getfixturevalue("singleton_pg")[0]
        if backend_name == "postgresql"
        else StorageBackend.for_path(tmp_path / "receipt.sqlite")
    )
    queue = IngressQueue(backend)
    queue.ensure_schema()
    assert queue.enqueue("provider-usage", "lane", {})
    message = queue.claim()
    usage = {
        "schema": "scale_provider_usage.v1", "claim_epoch": 1, "attempt": 1,
        "actual_tokens": 21, "actual_usd": None, "models": ["provider-model"], "provider_usage": None,
    }
    original = json.dumps(usage)
    with backend.begin() as conn:
        conn.execute(text(
            "INSERT INTO ingress_reply_outbox "
            "(message_id, fragment_index, payload, idempotency_key, status, claim_token, provider_usage_receipt) "
            "VALUES (:id, 0, 'reply', 'known', 'pending', 'claim-1', :payload), "
            "(:id, 1, 'legacy', 'old', 'pending', NULL, NULL)"
        ), {"id": message.id, "payload": original})
        conn.execute(text("UPDATE ingress_reply_outbox SET claim_token = 'claim-2' WHERE fragment_index=0"))
    with pytest.raises(IntegrityError, match="OUTBOX_PROVIDER_USAGE_IMMUTABLE"):
        with backend.begin() as conn:
            conn.execute(text("UPDATE ingress_reply_outbox SET provider_usage_receipt=:payload WHERE fragment_index=0"), {
                "payload": json.dumps({**usage, "claim_epoch": 2, "attempt": 2}),
            })
    with pytest.raises(IntegrityError, match="OUTBOX_PROVIDER_USAGE_IMMUTABLE"):
        with backend.begin() as conn:
            conn.execute(text("UPDATE ingress_reply_outbox SET provider_usage_receipt=:payload WHERE fragment_index=1"), {
                "payload": original,
            })
    with backend.connect() as conn:
        assert conn.execute(text(
            "SELECT claim_token, provider_usage_receipt FROM ingress_reply_outbox ORDER BY fragment_index"
        )).all() == [("claim-2", original), (None, None)]
