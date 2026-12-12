from __future__ import annotations

import pytest

sqlalchemy = pytest.importorskip("sqlalchemy")

from agent_py_agent.agent.migrations import MigrationError  # noqa: E402
from agent_py_agent.agent.runtime_schema import (  # noqa: E402
    apply_runtime_migrations,
    require_runtime_schema_current,
    runtime_migrations,
)
from agent_py_agent.agent.storage_backend import StorageBackend  # noqa: E402


def test_scale_schema_is_migration_owned_and_readiness_is_read_only(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "runtime.db")
    with pytest.raises(MigrationError):
        require_runtime_schema_current(db)
    assert sqlalchemy.inspect(db.engine).get_table_names() == []
    assert [item.version for item in apply_runtime_migrations(db)] == [1, 2, 3, 14, 15, 16, 18, 19]
    require_runtime_schema_current(db)
    tables = sqlalchemy.inspect(db.engine).get_table_names()
    assert "ingress_messages" in tables
    assert "my_agent_schema_migrations" in tables
    assert "ingress_reply_outbox" in tables
    assert "ingress_queue_counts" in tables


def test_runtime_migrations_upgrade_legacy_ingress_table(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "legacy.db")
    with db.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE ingress_messages ("
            "id INTEGER PRIMARY KEY, dedup_key TEXT NOT NULL UNIQUE, lane TEXT NOT NULL, "
            "payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL, "
            "claim_token TEXT, lease_until BIGINT, created_at BIGINT NOT NULL)"
        )
        conn.exec_driver_sql(
            "INSERT INTO ingress_messages VALUES "
            "(1, 'd1', 'lane', '{}', 'pending', 0, NULL, NULL, 1)"
        )
    apply_runtime_migrations(db)
    with db.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT dedup_key, next_visible_at, last_error FROM ingress_messages WHERE id=1"
        ).one()
    assert tuple(row) == ("d1", 0, None)


def test_scale_migration_registry_includes_release_channel_and_owner_manifest(tmp_path) -> None:
    db = StorageBackend.for_path(tmp_path / "registry.db")
    migrations = runtime_migrations(db, include_scale_data=True, app_role="my_agent_app")
    assert [item.version for item in migrations] == list(range(1, 20))
    assert migrations[6].name == "expand_release_channel"
    assert migrations[8].name == "expand_owner_file_manifest"
    assert migrations[10].name == "expand_owner_snapshot_head"
    assert migrations[11].name == "secure_owner_snapshot_head_rls"
    assert migrations[12].name == "expand_owner_manifest_generation"
    assert migrations[13].name == "expand_queue_fences"
    assert migrations[14].name == "index_queue_fences"
    assert migrations[15].name == "expand_queue_counts"
    assert migrations[16].name == "grant_queue_extensions"
    assert migrations[17].name == "expand_ingress_delivery_attempts"
    assert migrations[18].name == "expand_outbox_provider_usage_receipt"
