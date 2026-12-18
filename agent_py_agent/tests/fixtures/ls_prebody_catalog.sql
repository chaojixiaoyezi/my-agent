-- Unchanged fresh pre-body catalog declarations from local_storage/schema.py at
-- d28d39a58 (Nov 17), ab49748e1 (1203), 155d6e71a (1208), and 1c0e8c325 (1217.1).
-- The release-specific identity writes, stamp and optional FTS virtual table are set by the fixture.
CREATE TABLE IF NOT EXISTS metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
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
    );
CREATE INDEX IF NOT EXISTS idx_records_source
    ON records(source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_records_updated
    ON records(updated_at);
CREATE INDEX IF NOT EXISTS idx_records_source_updated_id
    ON records(source_type, updated_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        record_id TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    );
CREATE TABLE IF NOT EXISTS task_registry (
        task_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,
        goal TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
CREATE INDEX IF NOT EXISTS idx_task_registry_session ON task_registry(session_id);
CREATE INDEX IF NOT EXISTS idx_task_registry_user ON task_registry(user_id);
CREATE INDEX IF NOT EXISTS idx_task_registry_status ON task_registry(status);
CREATE INDEX IF NOT EXISTS idx_task_registry_updated ON task_registry(updated_at);
INSERT INTO metadata(key, value)
    VALUES('task_registry_enabled', 'true')
    ON CONFLICT(key) DO UPDATE SET value=excluded.value;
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
    );
CREATE INDEX IF NOT EXISTS idx_agent_runs_root ON legacy_agent_runs(root_task_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_parent ON legacy_agent_runs(parent_run_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON legacy_agent_runs(status);
CREATE INDEX IF NOT EXISTS idx_agent_runs_updated ON legacy_agent_runs(updated_at);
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
    );
CREATE INDEX IF NOT EXISTS idx_task_rollups_updated ON task_rollups(updated_at);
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
    );
CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_run ON runtime_gate_ledger(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_task ON runtime_gate_ledger(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_idem ON runtime_gate_ledger(run_id, idempotency_key);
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
    );
CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_operations_business_key
    ON tool_operations(owner_id, idempotency_namespace, idempotency_key)
    WHERE idempotency_scope = 'business' AND idempotency_key <> '';
CREATE INDEX IF NOT EXISTS idx_tool_operations_run ON tool_operations(owner_id, run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tool_operations_status ON tool_operations(owner_id, status, updated_at);
