"""在测试中直接驱动 Gateway 的进度投影、快照构建和单步索引维护。"""


def public_progress(path, since, **options):
    from agent_py_agent.agent.gateway_parts.http_handlers import _project_public_progress_rows
    from agent_py_agent.agent.gateway_parts.progress_reader import read_progress_lines

    rows, cursor = read_progress_lines(path, since)
    return _project_public_progress_rows(rows, next_cursor=cursor, **options)


def publish_inline(view, scope, build):
    entry = view._scope(scope, build)
    if entry is not None:
        return view._build_and_publish(entry, raise_errors=True, export=False)
    return None


def backfill_audit_step(index, *, limit):
    with index.connection() as connection:
        return index._backfill_audit_step(connection, limit=limit)


def prune_history_step(index, *, cutoff, max_rows):
    with index.connection() as connection:
        return index._prune_history_step(connection, cutoff=cutoff, max_rows=max_rows)
