"""正式运行库 schema 注册表与 expand-contract 部署入口。"""

from __future__ import annotations

from agent_py_agent.agent.migrations import Migration, MigrationRunner
from agent_py_agent.agent.storage_backend import StorageBackend

try:
    from sqlalchemy import inspect, text
except ImportError:  # pragma: no cover - 构造 StorageBackend 时已有清晰错误
    inspect = text = None

_VERSION_TABLE = "my_agent_schema_migrations"


def _create_ingress_table(conn) -> None:
    from agent_py_agent.agent.ingress_queue import _messages_table

    table = _messages_table(__import__("sqlalchemy").MetaData())
    table.create(conn, checkfirst=True)


def _expand_ingress_columns(conn) -> None:
    existing = {str(col["name"]) for col in inspect(conn).get_columns("ingress_messages")}
    additions = {
        "next_visible_at": "BIGINT NOT NULL DEFAULT 0",
        "last_error": "TEXT",
    }
    for name, definition in additions.items():
        if name not in existing:
            conn.execute(text(f"ALTER TABLE ingress_messages ADD COLUMN {name} {definition}"))


def _create_claim_index(conn) -> None:
    dialect = conn.dialect.name
    concurrently = " CONCURRENTLY" if dialect == "postgresql" else ""
    conn.execute(
        text(
            f"CREATE INDEX{concurrently} IF NOT EXISTS ix_ingress_status_visible "
            "ON ingress_messages (status, next_visible_at, created_at)"
        )
    )


def _create_tenant_runtime_state(conn) -> None:
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS tenant_runtime_state ("
            "tenant TEXT NOT NULL, state_key TEXT NOT NULL, payload TEXT NOT NULL, "
            "updated_at BIGINT NOT NULL, PRIMARY KEY (tenant, state_key))"
        )
    )


def _expand_release_channel(conn) -> None:
    existing = {str(col["name"]) for col in inspect(conn).get_columns("ingress_messages")}
    if "release_channel" not in existing:
        conn.execute(
            text(
                "ALTER TABLE ingress_messages ADD COLUMN release_channel "
                "VARCHAR(20) NOT NULL DEFAULT 'stable'"
            )
        )


def _create_release_claim_index(conn) -> None:
    concurrently = " CONCURRENTLY" if conn.dialect.name == "postgresql" else ""
    conn.execute(
        text(
            f"CREATE INDEX{concurrently} IF NOT EXISTS ix_ingress_release_status_visible "
            "ON ingress_messages (release_channel, status, next_visible_at, created_at)"
        )
    )


def _create_owner_file_manifest(conn) -> None:
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS owner_file_manifest ("
            "tenant TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL, "
            "relative_path TEXT NOT NULL, object_key TEXT NOT NULL, content_sha256 TEXT NOT NULL, "
            "size_bytes BIGINT NOT NULL, file_mode INTEGER NOT NULL, updated_at BIGINT NOT NULL, "
            "PRIMARY KEY (tenant, owner_kind, owner_id, relative_path))"
        )
    )


def _secure_owner_file_manifest(conn, app_role: str) -> None:
    if not app_role or not app_role.replace("_", "").isalnum():
        raise ValueError("DATABASE_APP_ROLE 非法")
    policy = "owner_file_manifest_tenant_isolation"
    predicate = "tenant = current_setting('app.tenant_id', true)"
    conn.execute(text("ALTER TABLE owner_file_manifest ENABLE ROW LEVEL SECURITY"))
    conn.execute(text("ALTER TABLE owner_file_manifest FORCE ROW LEVEL SECURITY"))
    conn.execute(text(f"DROP POLICY IF EXISTS {policy} ON owner_file_manifest"))
    conn.execute(
        text(
            f"CREATE POLICY {policy} ON owner_file_manifest "
            f"USING ({predicate}) WITH CHECK ({predicate})"
        )
    )
    conn.execute(text("REVOKE ALL ON owner_file_manifest FROM PUBLIC"))
    conn.execute(
        text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON owner_file_manifest TO {app_role}")
    )


# LLM: 独立 migration Job 创建租约头表；只扩展 schema，不迁移既有清单或启用增量模式。
# 函数用途: 创建由数据库时钟围栏的 owner 快照头表。
def _create_owner_snapshot_head(conn) -> None:
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS owner_snapshot_head (tenant TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL, version BIGINT NOT NULL DEFAULT 0, holder TEXT NULL, holder_incarnation TEXT NULL, lease_expires_at TIMESTAMPTZ NULL, updated_at BIGINT NOT NULL, PRIMARY KEY (tenant, owner_kind, owner_id))"
    ))


# LLM: 租约头与文件清单使用相同的事务租户谓词；应用角色不得绕过强制行级隔离。
# 函数用途: 为快照头表配置强制 RLS 和最小应用权限。
def _secure_owner_snapshot_head(conn, app_role: str) -> None:
    if not app_role or not app_role.replace("_", "").isalnum():
        raise ValueError("DATABASE_APP_ROLE 非法")
    policy = "owner_snapshot_head_tenant_isolation"
    predicate = "tenant = current_setting('app.tenant_id', true)"
    conn.execute(text("ALTER TABLE owner_snapshot_head ENABLE ROW LEVEL SECURITY"))
    conn.execute(text("ALTER TABLE owner_snapshot_head FORCE ROW LEVEL SECURITY"))
    conn.execute(text(f"DROP POLICY IF EXISTS {policy} ON owner_snapshot_head"))
    conn.execute(text(
        f"CREATE POLICY {policy} ON owner_snapshot_head "
        f"USING ({predicate}) WITH CHECK ({predicate})"
    ))
    conn.execute(text("REVOKE ALL ON owner_snapshot_head FROM PUBLIC"))
    conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON owner_snapshot_head TO {app_role}"))


def _enable_tenant_runtime_rls(conn, app_role: str) -> None:
    if not app_role or not app_role.replace("_", "").isalnum():
        raise ValueError("DATABASE_APP_ROLE 非法")
    policy = "tenant_runtime_state_tenant_isolation"
    predicate = "tenant = current_setting('app.tenant_id', true)"
    conn.execute(text("ALTER TABLE tenant_runtime_state ENABLE ROW LEVEL SECURITY"))
    conn.execute(text("ALTER TABLE tenant_runtime_state FORCE ROW LEVEL SECURITY"))
    conn.execute(text(f"DROP POLICY IF EXISTS {policy} ON tenant_runtime_state"))
    conn.execute(
        text(
            f"CREATE POLICY {policy} ON tenant_runtime_state "
            f"USING ({predicate}) WITH CHECK ({predicate})"
        )
    )
    conn.execute(text("REVOKE ALL ON tenant_runtime_state FROM PUBLIC"))
    conn.execute(
        text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_runtime_state TO {app_role}")
    )


def _grant_scale_application_schema(conn, app_role: str) -> None:
    if not app_role or not app_role.replace("_", "").isalnum():
        raise ValueError("DATABASE_APP_ROLE 非法")
    conn.execute(
        text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ingress_messages TO {app_role}")
    )
    conn.execute(
        text(f"GRANT USAGE, SELECT ON SEQUENCE ingress_messages_id_seq TO {app_role}")
    )
    conn.execute(text(f"GRANT SELECT ON my_agent_schema_migrations TO {app_role}"))


# LLM: 规模迁移只追加版本；旧 Pod 的版本检查仍允许数据库已有更高版本。
# 函数用途: 注册普通队列和可选规模数据的顺序迁移。
def _create_owner_manifest_generation(conn, app_role: str) -> None:
    """同事务安装变更投影/RLS/触发器，旧 writer 也不能绕过清单代次。"""
    if not app_role or not app_role.replace('_', '').isalnum():
        raise ValueError('DATABASE_APP_ROLE 非法')
    statements = (
        'ALTER TABLE owner_snapshot_head ADD COLUMN IF NOT EXISTS change_floor BIGINT NOT NULL DEFAULT 0',
        '''CREATE TABLE IF NOT EXISTS owner_file_changes (
            tenant TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
            relative_path TEXT NOT NULL, version BIGINT NOT NULL, removed BOOLEAN NOT NULL,
            PRIMARY KEY(tenant,owner_kind,owner_id,relative_path))''',
        'CREATE INDEX IF NOT EXISTS ix_owner_file_changes_generation ON owner_file_changes(tenant,owner_kind,owner_id,version)',
        'ALTER TABLE owner_file_changes ENABLE ROW LEVEL SECURITY',
        'ALTER TABLE owner_file_changes FORCE ROW LEVEL SECURITY',
        'DROP POLICY IF EXISTS owner_file_changes_tenant_isolation ON owner_file_changes',
        '''CREATE POLICY owner_file_changes_tenant_isolation ON owner_file_changes
            USING (tenant = current_setting('app.tenant_id', true))
            WITH CHECK (tenant = current_setting('app.tenant_id', true))''',
        'REVOKE ALL ON owner_file_changes FROM PUBLIC',
        f'GRANT SELECT,INSERT,UPDATE,DELETE ON owner_file_changes TO {app_role}',
        '''CREATE OR REPLACE FUNCTION my_agent_owner_file_changed(t TEXT,k TEXT,o TEXT,p TEXT,deleted BOOLEAN)
            RETURNS VOID LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
            DECLARE next_version BIGINT; floor_version BIGINT;
            BEGIN
                INSERT INTO owner_snapshot_head(tenant,owner_kind,owner_id,version,updated_at)
                    VALUES(t,k,o,1,(extract(epoch from clock_timestamp())*1000)::bigint)
                    ON CONFLICT(tenant,owner_kind,owner_id) DO UPDATE
                    SET version=owner_snapshot_head.version+1,updated_at=EXCLUDED.updated_at
                    RETURNING version INTO next_version;
                INSERT INTO owner_file_changes(tenant,owner_kind,owner_id,relative_path,version,removed)
                    VALUES(t,k,o,p,next_version,deleted)
                    ON CONFLICT(tenant,owner_kind,owner_id,relative_path) DO UPDATE
                    SET version=EXCLUDED.version,removed=EXCLUDED.removed;
                IF next_version % 64 = 0 THEN
                    UPDATE owner_snapshot_head SET change_floor=GREATEST(change_floor,next_version-65536)
                        WHERE tenant=t AND owner_kind=k AND owner_id=o RETURNING change_floor INTO floor_version;
                    WITH obsolete AS (SELECT ctid FROM owner_file_changes
                        WHERE tenant=t AND owner_kind=k AND owner_id=o AND version<=floor_version
                        ORDER BY version LIMIT 128)
                        DELETE FROM owner_file_changes WHERE ctid IN (SELECT ctid FROM obsolete);
                END IF;
            END $$''',
        '''CREATE OR REPLACE FUNCTION my_agent_owner_manifest_generation()
            RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    PERFORM my_agent_owner_file_changed(OLD.tenant,OLD.owner_kind,OLD.owner_id,OLD.relative_path,TRUE);
                ELSE
                    IF TG_OP = 'UPDATE' AND (OLD.tenant,OLD.owner_kind,OLD.owner_id,OLD.relative_path)
                        IS DISTINCT FROM (NEW.tenant,NEW.owner_kind,NEW.owner_id,NEW.relative_path) THEN
                        PERFORM my_agent_owner_file_changed(OLD.tenant,OLD.owner_kind,OLD.owner_id,OLD.relative_path,TRUE);
                    END IF;
                    PERFORM my_agent_owner_file_changed(NEW.tenant,NEW.owner_kind,NEW.owner_id,NEW.relative_path,FALSE);
                END IF;
                RETURN NULL;
            END $$''',
        'REVOKE ALL ON FUNCTION my_agent_owner_file_changed(TEXT,TEXT,TEXT,TEXT,BOOLEAN) FROM PUBLIC',
        f'GRANT EXECUTE ON FUNCTION my_agent_owner_file_changed(TEXT,TEXT,TEXT,TEXT,BOOLEAN) TO {app_role}',
        'DROP TRIGGER IF EXISTS owner_manifest_generation ON owner_file_manifest',
        '''CREATE TRIGGER owner_manifest_generation AFTER INSERT OR UPDATE OR DELETE ON owner_file_manifest
            FOR EACH ROW EXECUTE FUNCTION my_agent_owner_manifest_generation()''',
    )
    for statement in statements:
        conn.execute(text(statement))


def _expand_queue_fences(conn) -> None:
    columns = {item["name"] for item in inspect(conn).get_columns("ingress_messages")}
    for name, definition in {
        "release_channel": "VARCHAR(20) NOT NULL DEFAULT 'stable'",
        "version": "BIGINT NOT NULL DEFAULT 0",
        "finalized_at": "BIGINT",
        "last_claim_at": "BIGINT",
    }.items():
        if name not in columns:
            conn.execute(text(f"ALTER TABLE ingress_messages ADD COLUMN {name} {definition}"))
    # 旧终态没有完成时间；从升级时起完整保留一个重投窗口。
    clock = (
        "CAST(EXTRACT(EPOCH FROM clock_timestamp()) * 1000 AS BIGINT)"
        if conn.dialect.name == "postgresql"
        else "CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)"
    )
    conn.execute(text(
        f"UPDATE ingress_messages SET finalized_at = {clock} "
        "WHERE status IN ('completed', 'failed') AND finalized_at IS NULL"
    ))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS ingress_reply_outbox (
            message_id BIGINT NOT NULL REFERENCES ingress_messages(id) ON DELETE CASCADE,
            fragment_index INTEGER NOT NULL, payload TEXT NOT NULL,
            idempotency_key VARCHAR(200) NOT NULL UNIQUE, status VARCHAR(20) NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, claim_token VARCHAR(64), lease_until BIGINT,
            next_visible_at BIGINT NOT NULL DEFAULT 0, first_attempt_at BIGINT, reconcile_until BIGINT,
            finalized_at BIGINT, last_error TEXT, provider_message_id TEXT, provider_code INTEGER, token_count BIGINT,
            PRIMARY KEY (message_id, fragment_index)
        )
    """))


def _create_queue_fence_indexes(conn) -> None:
    concurrently = " CONCURRENTLY" if conn.dialect.name == "postgresql" else ""
    indexes = (
        ("UNIQUE", "ux_ingress_claim_token", "(claim_token) WHERE claim_token IS NOT NULL"),
        ("", "ix_ingress_finalized", "(release_channel, finalized_at, id) WHERE status IN ('completed', 'failed')"),
        ("", "ix_ingress_lease", "(lease_until, id) WHERE status = 'claimed'"),
        ("", "ix_ingress_claimed_lane", "(lane) WHERE status = 'claimed'"),
        ("", "ix_ingress_pending_lane",
         "(release_channel, lane, created_at, id) WHERE status = 'pending'"),
        ("", "ix_ingress_pending_visibility",
         "(release_channel, (CASE WHEN created_at > next_visible_at THEN created_at ELSE next_visible_at END), id) "
         "WHERE status = 'pending'"),
    )
    for unique, name, columns in indexes:
        if concurrently:
            valid = conn.execute(text(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
            ), {"name": name}).scalar_one_or_none()
            if valid is False:
                conn.execute(text(f"DROP INDEX CONCURRENTLY {name}"))
        conn.execute(text(f"CREATE {unique} INDEX{concurrently} IF NOT EXISTS {name} ON ingress_messages {columns}"))


_QUEUE_STATES = ("pending", "claimed", "completed", "failed")


def _create_queue_counts(conn) -> None:
    """安装事务内投影；旧版生产者写同一表时也更新配额和探针。"""
    conn.execute(text("""
        CREATE TABLE ingress_queue_counts (
            scope VARCHAR(16) NOT NULL, scope_key VARCHAR(200) NOT NULL,
            pending BIGINT NOT NULL DEFAULT 0, claimed BIGINT NOT NULL DEFAULT 0,
            completed BIGINT NOT NULL DEFAULT 0, failed BIGINT NOT NULL DEFAULT 0,
            last_claim_at BIGINT, PRIMARY KEY (scope, scope_key)
        )
    """))
    postgres = conn.dialect.name == "postgresql"
    if postgres:
        conn.execute(text("LOCK TABLE ingress_messages IN SHARE ROW EXCLUSIVE MODE"))
    columns = ", ".join(_QUEUE_STATES)
    for scope, key in (("global", "''"), ("lane", "lane"), ("channel", "release_channel")):
        counts = ", ".join(f"SUM(CASE WHEN status = '{state}' THEN 1 ELSE 0 END)" for state in _QUEUE_STATES)
        group = f"GROUP BY {key}" if scope != "global" else "HAVING COUNT(*) > 0"
        where = "WHERE status IN ('pending', 'claimed')" if scope == "lane" else ""
        conn.execute(text(
            f"INSERT INTO ingress_queue_counts (scope, scope_key, {columns}, last_claim_at) "
            f"SELECT '{scope}', {key}, {counts}, MAX(last_claim_at) FROM ingress_messages {where} {group}"
        ))

    def statements(row: str, sign: int) -> str:
        parts = []
        for scope, key in (("global", "''"), ("channel", f"{row}.release_channel"), ("lane", f"{row}.lane")):
            delta = ", ".join(f"CASE WHEN {row}.status = '{state}' THEN {sign} ELSE 0 END" for state in _QUEUE_STATES)
            last_claim = f"{row}.last_claim_at" if sign > 0 and scope == "channel" else "NULL"
            condition = (
                f"WHERE {row}.status IN ('pending', 'claimed')" if scope == "lane" else "WHERE 1 = 1"
            )
            changes = ", ".join(
                f"{state} = ingress_queue_counts.{state} + excluded.{state}" for state in _QUEUE_STATES
            )
            parts.append(
                f"INSERT INTO ingress_queue_counts (scope, scope_key, {columns}, last_claim_at) "
                f"SELECT '{scope}', {key}, {delta}, {last_claim} {condition} "
                f"ON CONFLICT(scope, scope_key) DO UPDATE SET {changes}, last_claim_at = CASE "
                "WHEN ingress_queue_counts.last_claim_at IS NULL OR excluded.last_claim_at > ingress_queue_counts.last_claim_at "
                "THEN excluded.last_claim_at ELSE ingress_queue_counts.last_claim_at END;"
            )
            if scope == "lane" and sign < 0:
                parts.append(
                    f"DELETE FROM ingress_queue_counts WHERE scope = 'lane' AND scope_key = {key} "
                    "AND pending = 0 AND claimed = 0;"
                )
        return "\n".join(parts)

    plus, minus = statements("NEW", 1), statements("OLD", -1)
    if postgres:
        conn.execute(text(f"""
            CREATE FUNCTION ingress_queue_count_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' AND NEW.status = OLD.status
                    AND NEW.lane = OLD.lane AND NEW.release_channel = OLD.release_channel THEN
                    RETURN NULL;
                END IF;
                IF TG_OP <> 'INSERT' THEN
                    {minus}
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    {plus}
                END IF;
                RETURN NULL;
            END $$;
        """))
        conn.execute(text("""
            CREATE TRIGGER ingress_queue_count_change AFTER INSERT OR UPDATE OF status, lane, release_channel
            OR DELETE ON ingress_messages FOR EACH ROW EXECUTE FUNCTION ingress_queue_count_change()
        """))
    else:
        for event, body in (
            ("INSERT", plus),
            ("DELETE", minus),
            ("UPDATE OF status, lane, release_channel", minus + plus),
        ):
            conn.execute(text(
                f"CREATE TRIGGER ingress_queue_count_{event.split()[0].lower()} AFTER {event} "
                f"ON ingress_messages BEGIN {body} END"
            ))


def _grant_queue_extensions(conn, app_role: str) -> None:
    if not app_role or not app_role.replace("_", "").isalnum():
        raise ValueError("DATABASE_APP_ROLE 非法")
    for table in ("ingress_reply_outbox", "ingress_queue_counts"):
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {app_role}"))


def _expand_delivery_attempts(conn) -> None:
    columns = {column["name"] for column in inspect(conn).get_columns("ingress_messages")}
    if "delivery_attempts" not in columns:
        conn.execute(text("ALTER TABLE ingress_messages ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0"))
        conn.execute(text("UPDATE ingress_messages SET delivery_attempts = attempts WHERE attempts > 0"))


def _expand_outbox_provider_receipt(conn) -> None:
    conn.execute(text("ALTER TABLE ingress_reply_outbox ADD COLUMN provider_usage_receipt TEXT"))
    if conn.dialect.name == "postgresql":
        conn.execute(text("""
            CREATE FUNCTION ingress_provider_usage_immutable() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.provider_usage_receipt IS DISTINCT FROM OLD.provider_usage_receipt THEN
                    RAISE EXCEPTION 'OUTBOX_PROVIDER_USAGE_IMMUTABLE: provider_usage_receipt is fixed at staging'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END $$;
        """))
        conn.execute(text("""
            CREATE TRIGGER ingress_provider_usage_immutable
            BEFORE UPDATE OF provider_usage_receipt ON ingress_reply_outbox
            FOR EACH ROW EXECUTE FUNCTION ingress_provider_usage_immutable()
        """))
    else:
        conn.execute(text("""
            CREATE TRIGGER ingress_provider_usage_immutable
            BEFORE UPDATE OF provider_usage_receipt ON ingress_reply_outbox
            WHEN NEW.provider_usage_receipt IS NOT OLD.provider_usage_receipt
            BEGIN
                SELECT RAISE(ABORT, 'OUTBOX_PROVIDER_USAGE_IMMUTABLE: provider_usage_receipt is fixed at staging');
            END
        """))


def runtime_migrations(
    backend: StorageBackend,
    *,
    include_scale_data: bool = False,
    app_role: str = "",
) -> tuple[Migration, ...]:
    base = (
        Migration(1, "expand_create_ingress_table", _create_ingress_table),
        Migration(2, "expand_ingress_retry_columns", _expand_ingress_columns),
        Migration(
            3,
            "expand_ingress_claim_index",
            _create_claim_index,
            transactional=not backend.is_postgres,
        ),
    )
    queue_extensions = (
        Migration(14, "expand_queue_fences", _expand_queue_fences),
        Migration(15, "index_queue_fences", _create_queue_fence_indexes, transactional=not backend.is_postgres),
        Migration(16, "expand_queue_counts", _create_queue_counts),
    )
    queue_receipts = (
        Migration(18, "expand_ingress_delivery_attempts", _expand_delivery_attempts),
        Migration(19, "expand_outbox_provider_usage_receipt", _expand_outbox_provider_receipt),
    )
    if not include_scale_data:
        return base + queue_extensions + queue_receipts
    return base + (
        Migration(4, "expand_tenant_runtime_state", _create_tenant_runtime_state),
        Migration(5, "secure_tenant_runtime_state_rls", lambda conn: _enable_tenant_runtime_rls(conn, app_role)),
        Migration(6, "grant_scale_application_schema", lambda conn: _grant_scale_application_schema(conn, app_role)),
        Migration(7, "expand_release_channel", _expand_release_channel),
        Migration(
            8,
            "expand_release_claim_index",
            _create_release_claim_index,
            transactional=not backend.is_postgres,
        ),
        Migration(9, "expand_owner_file_manifest", _create_owner_file_manifest),
        Migration(
            10,
            "secure_owner_file_manifest_rls",
            lambda conn: _secure_owner_file_manifest(conn, app_role),
        ),
        Migration(11, "expand_owner_snapshot_head", _create_owner_snapshot_head),
        Migration(12, "secure_owner_snapshot_head_rls", lambda conn: _secure_owner_snapshot_head(conn, app_role)),
        Migration(13, "expand_owner_manifest_generation", lambda conn: _create_owner_manifest_generation(conn, app_role)),
    ) + queue_extensions + (
        Migration(17, "grant_queue_extensions", lambda conn: _grant_queue_extensions(conn, app_role)),
    ) + queue_receipts


def runtime_migration_runner(
    backend: StorageBackend,
    *,
    include_scale_data: bool = False,
    app_role: str = "",
) -> MigrationRunner:
    return MigrationRunner(
        backend,
        runtime_migrations(backend, include_scale_data=include_scale_data, app_role=app_role),
        table_name=_VERSION_TABLE,
    )


def apply_runtime_migrations(
    backend: StorageBackend,
    *,
    include_scale_data: bool = False,
    app_role: str = "",
) -> list[Migration]:
    """供独立 migration Job 调用；应用 Pod 不调用。"""
    applied = runtime_migration_runner(
        backend,
        include_scale_data=include_scale_data,
        app_role=app_role,
    ).apply_pending()
    _require_physical_schema(backend, include_scale_data=include_scale_data)
    return applied


def require_runtime_schema_current(
    backend: StorageBackend,
    *,
    include_scale_data: bool = False,
    app_role: str = "",
) -> None:
    """规模应用启动只读验版本；待迁移时 fail-closed，由 migration Job 先升级。"""
    runtime_migration_runner(
        backend,
        include_scale_data=include_scale_data,
        app_role=app_role,
    ).require_current()
    _require_physical_schema(backend, include_scale_data=include_scale_data)


def _require_physical_schema(backend: StorageBackend, *, include_scale_data: bool = False) -> None:
    inspector = inspect(backend.engine)
    if "ingress_messages" not in inspector.get_table_names():
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 ingress_messages")
    columns = {str(item["name"]) for item in inspector.get_columns("ingress_messages")}
    missing = {"next_visible_at", "last_error", "version", "finalized_at", "last_claim_at", "delivery_attempts"} - columns
    if missing:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺列 " + ",".join(sorted(missing)))
    index_sql = (
        "SELECT indexrelid::regclass::text FROM pg_index "
        "WHERE indrelid = 'ingress_messages'::regclass AND indisvalid"
        if backend.is_postgres
        else "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'ingress_messages'"
    )
    with backend.connect() as conn:
        indexes = set(conn.execute(text(index_sql)).scalars().all())
    if "ix_ingress_status_visible" not in indexes:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 ix_ingress_status_visible")
    expected_indexes = {
        "ux_ingress_claim_token", "ix_ingress_finalized", "ix_ingress_lease", "ix_ingress_claimed_lane",
        "ix_ingress_pending_lane", "ix_ingress_pending_visibility",
    }
    missing_indexes = expected_indexes - indexes
    if missing_indexes:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺索引 " + ",".join(sorted(missing_indexes)))
    for table in ("ingress_reply_outbox", "ingress_queue_counts"):
        if not inspector.has_table(table):
            raise RuntimeError(f"数据库迁移版本与物理 schema 漂移: 缺 {table}")
    outbox_columns = {item["name"] for item in inspector.get_columns("ingress_reply_outbox")}
    if "provider_usage_receipt" not in outbox_columns:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 ingress_reply_outbox.provider_usage_receipt")
    if include_scale_data:
        _require_scale_physical_schema(backend, inspector)


# LLM: 启动只读取物理 schema 和 RLS 标志，不在应用进程内执行迁移。
# 函数用途: 核对规模运行所需表、索引与强制租户隔离。
def _require_scale_physical_schema(backend: StorageBackend, inspector) -> None:
    if "tenant_runtime_state" not in inspector.get_table_names():
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 tenant_runtime_state")
    if "owner_file_manifest" not in inspector.get_table_names():
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 owner_file_manifest")
    if "owner_snapshot_head" not in inspector.get_table_names():
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 owner_snapshot_head")
    if "owner_file_changes" not in inspector.get_table_names():
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 owner_file_changes")
    if 'change_floor' not in {str(item['name']) for item in inspector.get_columns('owner_snapshot_head')}:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 owner change_floor")
    if 'ix_owner_file_changes_generation' not in {str(item['name']) for item in inspector.get_indexes('owner_file_changes')}:
        raise RuntimeError('数据库迁移版本与物理 schema 漂移: 缺 owner change generation 索引')
    ingress_columns = {str(item["name"]) for item in inspector.get_columns("ingress_messages")}
    if "release_channel" not in ingress_columns:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 release_channel")
    ingress_indexes = {str(item["name"]) for item in inspector.get_indexes("ingress_messages")}
    if "ix_ingress_release_status_visible" not in ingress_indexes:
        raise RuntimeError("数据库迁移版本与物理 schema 漂移: 缺 ix_ingress_release_status_visible")
    if not backend.is_postgres:
        return
    with backend.connect() as conn:
        flags = conn.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                "WHERE c.oid IN ('tenant_runtime_state'::regclass, 'owner_file_manifest'::regclass, 'owner_snapshot_head'::regclass, 'owner_file_changes'::regclass)"
            )
        ).all()
    if len(flags) != 4 or any(not bool(row.relrowsecurity) or not bool(row.relforcerowsecurity) for row in flags):
        raise RuntimeError("scale 租户表未同时 ENABLE/FORCE RLS")
    with backend.connect() as conn:
        enabled = conn.execute(text("SELECT count(*) FROM pg_trigger WHERE tgrelid='owner_file_manifest'::regclass "
                                    "AND tgname='owner_manifest_generation' AND tgenabled='O' AND NOT tgisinternal")).scalar_one()
    if enabled != 1:
        raise RuntimeError('owner 清单 generation 触发器缺失或停用')
    _require_scale_privileges(backend)


# LLM: readiness 只查询当前连接角色权限；缺少租约头写权时拒绝启动。
# 函数用途: 核对应用角色具备规模运行的必需权限。
def _require_scale_privileges(backend: StorageBackend) -> None:
    with backend.connect() as conn:
        privileges = conn.execute(
            text(
                "SELECT "
                "has_table_privilege(current_user, 'ingress_messages', 'SELECT,INSERT,UPDATE,DELETE') AS queue_ok, "
                "has_table_privilege(current_user, 'ingress_reply_outbox', 'SELECT,INSERT,UPDATE,DELETE') AS outbox_ok, "
                "has_table_privilege(current_user, 'ingress_queue_counts', 'SELECT,INSERT,UPDATE,DELETE') AS counts_ok, "
                "has_sequence_privilege(current_user, 'ingress_messages_id_seq', 'USAGE,SELECT') AS sequence_ok, "
                "has_table_privilege(current_user, 'tenant_runtime_state', 'SELECT,INSERT,UPDATE,DELETE') AS tenant_ok, "
                "has_table_privilege(current_user, 'owner_file_manifest', 'SELECT,INSERT,UPDATE,DELETE') AS owner_ok, "
                "has_table_privilege(current_user, 'owner_snapshot_head', 'SELECT,INSERT,UPDATE,DELETE') AS head_ok, "
                "has_table_privilege(current_user, 'owner_file_changes', 'SELECT,INSERT,UPDATE,DELETE') AS changes_ok, "
                "has_table_privilege(current_user, 'my_agent_schema_migrations', 'SELECT') AS version_ok"
            )
        ).one()
    if not all(
        (
            privileges.queue_ok,
            privileges.outbox_ok,
            privileges.counts_ok,
            privileges.sequence_ok,
            privileges.tenant_ok,
            privileges.owner_ok,
            privileges.head_ok,
            privileges.changes_ok,
            privileges.version_ok,
        )
    ):
        raise RuntimeError("当前应用角色缺少 scale schema 必需权限")


__all__ = [
    "apply_runtime_migrations",
    "require_runtime_schema_current",
    "runtime_migration_runner",
    "runtime_migrations",
]
