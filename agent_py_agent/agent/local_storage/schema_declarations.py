"""1117–1217.1 共用的结构声明，也是当前建表的基础。旧版指纹包含原 SQL 的空白。"""

# 事件身份在 metadata 中的持久键；旧版声明与当前事件读者须共用。
EVENTS_DB_IDENTITY_KEY = "events_db_identity"

# FTS5 records 索引的 schema 版本。中文检索失灵根因:默认 unicode61 把一整段汉字
# 当作 1 个 token(实测 sqlite 3.53 下 '记忆推送模式...' 整串=单 token),子串/词
# 永远 MATCH 不中,FTS5 对中文形同虚设(只能靠 LIKE 兜底,零排序、只扫 preview)。
# v2 改用 fts5 自带的 'trigram' 分词器(逐字三元组,子串可命中,零外部依赖)。
# 版本号变了就 DROP+重建 records_fts 并由 maintenance.rebuild_fts 回填正文。
_FTS_SCHEMA_VERSION = "2"
_FTS_SCHEMA_VERSION_KEY = "records_fts_schema_version"
LOCAL_DB_EPOCH_KEY = "local_db_epoch"
# trigram:子串级中文检索的关键。代价:① 查询 token 需 >=3 字符才可能命中
# (1-2 字查询由 search() 的 LIKE 兜底,已有逻辑);② 索引体积略增。
_FTS_TOKENIZE = "trigram"

PRE_BODY_BASE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY,
        source_type TEXT NOT NULL,
        source_id TEXT NOT NULL,
        title TEXT NOT NULL,
        content_path TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        content_preview TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        visibility TEXT NOT NULL DEFAULT 'private',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_source
    ON records(source_type, source_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_updated
    ON records(updated_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_source_updated_id
    ON records(source_type, updated_at DESC, id DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        record_id TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
)

# LLM: S2-1：本库事件身份只在缺行时生成一次随机值，之后不变；随结构摘要变化，存量库下次打开时补一次，不需要迁移。
#   任何不带走全部事件行的重建都必须换新身份，否则封存段会被"同一身份下已不在表中"误证明为可删。
_EVENTS_IDENTITY_SQL = (
    f"INSERT OR IGNORE INTO metadata(key, value) VALUES ('{LOCAL_DB_EPOCH_KEY}', '1')",
    f"INSERT OR IGNORE INTO metadata(key, value) VALUES ('{EVENTS_DB_IDENTITY_KEY}', lower(hex(randomblob(16))))",
)

_TASK_REGISTRY_SQL = (
    """
    CREATE TABLE IF NOT EXISTS task_registry (
        task_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,
        goal TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_registry_session ON task_registry(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_user ON task_registry(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_status ON task_registry(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_updated ON task_registry(updated_at)",
    """
    INSERT INTO metadata(key, value)
    VALUES('task_registry_enabled', 'true')
    ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """,
)

_CONTROL_PLANE_SQL = (
    # R1：旧 agent_runs 投影改名 legacy_agent_runs（3.txt R1 迁移顺序：新旧不得
    # 同名双权威——权威 agent_runs 现属 owner runtime.db）。新库直接建新名，
    # 旧库经 _migrate_legacy_agent_runs_rename 数据保留改名。
    """
    CREATE TABLE IF NOT EXISTS legacy_agent_runs (
        run_id TEXT PRIMARY KEY,
        root_task_id TEXT NOT NULL,
        parent_run_id TEXT NOT NULL DEFAULT '',
        depth INTEGER NOT NULL DEFAULT 0,
        role TEXT NOT NULL DEFAULT '',
        agent_name TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        progress REAL NOT NULL DEFAULT 0,
        current_step TEXT NOT NULL DEFAULT '',
        latest_summary TEXT NOT NULL DEFAULT '',
        workspace_path TEXT NOT NULL DEFAULT '',
        checkpoint_ref TEXT NOT NULL DEFAULT '',
        latest_compact_ref TEXT NOT NULL DEFAULT '',
        compact_count INTEGER NOT NULL DEFAULT 0,
        heartbeat_at REAL NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_root ON legacy_agent_runs(root_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_parent ON legacy_agent_runs(parent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON legacy_agent_runs(status)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_updated ON legacy_agent_runs(updated_at)",
    """
    CREATE TABLE IF NOT EXISTS task_rollups (
        task_id TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT '',
        progress REAL NOT NULL DEFAULT 0,
        running_agents INTEGER NOT NULL DEFAULT 0,
        blocked_agents INTEGER NOT NULL DEFAULT 0,
        completed_agents INTEGER NOT NULL DEFAULT 0,
        failed_agents INTEGER NOT NULL DEFAULT 0,
        latest_summary TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_rollups_updated ON task_rollups(updated_at)",
)

_RUNTIME_GATE_LEDGER_SQL = (
    """
    CREATE TABLE IF NOT EXISTS runtime_gate_ledger (
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        operation_id TEXT NOT NULL,
        tool TEXT NOT NULL DEFAULT '',
        parameters_json TEXT NOT NULL DEFAULT '{}',
        runtime_gate_json TEXT NOT NULL DEFAULT '{}',
        idempotency_key TEXT NOT NULL DEFAULT '',
        args_hash TEXT NOT NULL DEFAULT '',
        approval_id TEXT NOT NULL DEFAULT '',
        result_ref TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(run_id, operation_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_run ON runtime_gate_ledger(run_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_task ON runtime_gate_ledger(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_idem ON runtime_gate_ledger(run_id, idempotency_key)",
)

_TOOL_OPERATIONS_SQL = (
    """
    CREATE TABLE IF NOT EXISTS tool_operations (
        owner_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        operation_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        args_hash TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        idempotency_scope TEXT NOT NULL,
        idempotency_namespace TEXT NOT NULL,
        status TEXT NOT NULL,
        holder_id TEXT NOT NULL,
        holder_host TEXT NOT NULL DEFAULT '',
        holder_pid INTEGER NOT NULL DEFAULT 0,
        holder_process_start_token TEXT NOT NULL DEFAULT '',
        generation INTEGER NOT NULL DEFAULT 1,
        lease_expires_at REAL NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        error_code TEXT NOT NULL DEFAULT '',
        unknown_reason TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL NOT NULL DEFAULT 0,
        attempt_id TEXT NOT NULL DEFAULT '',
        first_dispatch_at REAL,
        component_receipts_json TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY(owner_id, run_id, operation_id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_operations_business_key
    ON tool_operations(owner_id, idempotency_namespace, idempotency_key)
    WHERE idempotency_scope = 'business' AND idempotency_key <> ''
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_run ON tool_operations(owner_id, run_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_status ON tool_operations(owner_id, status, updated_at)",
)


_TOOL_OPERATION_COLUMN_SQL = (
    ("attempt_id", "ALTER TABLE tool_operations ADD COLUMN attempt_id TEXT NOT NULL DEFAULT ''"),
    ("first_dispatch_at", "ALTER TABLE tool_operations ADD COLUMN first_dispatch_at REAL"),
    ("component_receipts_json", "ALTER TABLE tool_operations ADD COLUMN component_receipts_json TEXT NOT NULL DEFAULT '[]'"),
)


_LOCAL_MIGRATION_SQL = ("ALTER TABLE agent_runs RENAME TO legacy_agent_runs",)
_FTS_TABLE_SQL = "CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(id UNINDEXED, title, content, tokenize='{tokenizer}')"
_FTS_DROP_SQL = "DROP TABLE IF EXISTS records_fts"
_FTS_REBUILD_PENDING_KEY = "records_fts_rebuild_pending"
_LOCAL_STATE_SQL = "INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
