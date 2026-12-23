"""已消费本人输入的公开回复欠账；只保存身份，不复制正文或凭据。"""
from __future__ import annotations

from contextlib import closing

from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from .observation_index import (
    guidance_table_marker,
    is_conv_table_marked,
    note_conv_db_mutation,
    observations_table_marker,
    query_conv_turn_flags,
    resolve_conv_db_scope,
)

# 每次公开答复最多固定这一页义务，后续输入沿FIFO等待下一次交付。
PENDING_REPLY_PAGE_SIZE = 64


def direct_user_input(entry) -> bool:
    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    return metadata.get('kind') == 'active_turn_user_input' and not metadata.get('origin_kind')


def _active_db_scope(storage) -> tuple | None:
    resolved = resolve_conv_db_scope(storage.root)
    if resolved is None:
        return None
    owner_root, conv_scope = resolved
    marker = guidance_table_marker(conv_scope)
    if is_conv_table_marked(owner_root, marker):
        if kept_files.is_writable_process():
            from .store_guidance_ledger import GuidanceLedger

            GuidanceLedger(storage).pending_index().ensure_db_active()
        return owner_root, conv_scope
    if not kept_files.is_writable_process():
        return None
    from .store_guidance_ledger import GuidanceLedger

    GuidanceLedger(storage).pending_index().ensure_db_active()
    return owner_root, conv_scope


# LLM: H17D-03：不得用原始FD打开再关闭库文件来预建私有文件：POSIX记录锁按(进程, inode)归属，同进程关闭该inode上的任一FD
#   都会释放本进程在它上面的全部fcntl锁，另一线程连接正持有的SQLite锁会被悄悄放掉。改用sqlite_scope的出生原语：已存在的库
#   只做不跟随链接的身份检查、不打开；缺失时在临时名上建0600私有文件、先关闭再链接到正式名，永不触碰在用的inode。
# 函数用途: 打开（必要时私有新建）回复欠账库并确保表结构。
def _connection(storage):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import ensure_private_sqlite_birth
    path = storage.guidance_reply_obligations_path
    ensure_private_sqlite_birth(path)
    connection = open_budgeted_sqlite(path, timeout=5)
    try:
        # 反复设置相同的 auto_vacuum 也会改库头、写回滚日志。既有 NONE 库不能靠 PRAGMA 原地迁移。
        vacuum = connection.execute('PRAGMA auto_vacuum').fetchone()[0]
        if vacuum == 1 or (vacuum == 0 and connection.execute('PRAGMA page_count').fetchone()[0] == 0):
            connection.execute('PRAGMA auto_vacuum = INCREMENTAL')
        connection.execute('PRAGMA journal_size_limit = 1048576')
        connection.execute('CREATE TABLE IF NOT EXISTS replies ('
                           'input_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, task_id TEXT NOT NULL, dedupe_key TEXT NOT NULL, '
                           'delivery_committed INTEGER NOT NULL DEFAULT 0, CHECK(length(input_id)>0))')
        columns = {row[1] for row in connection.execute('PRAGMA table_info(replies)')}
        if 'delivery_committed' not in columns:
            connection.execute('ALTER TABLE replies ADD COLUMN delivery_committed INTEGER NOT NULL DEFAULT 0')
        connection.execute('CREATE INDEX IF NOT EXISTS pending_reply_page_scope '
                           'ON replies(thread_id, task_id, delivery_committed)')
        connection.execute('DROP INDEX IF EXISTS pending_reply_scope')
    except BaseException:
        connection.close()
        raise
    return connection


def register(storage, entries, *, task_id='', delivered=False):
    if delivered:
        return
    rows = []
    for entry in entries:
        if not direct_user_input(entry):
            continue
        metadata = entry.metadata
        thread = str(metadata.get('thread_id') or '')
        task = str(task_id or (entry.target_id if entry.target_type == 'task' else ''))
        if thread and task:
            rows.append((entry.guidance_id, thread, task, str(metadata.get("dedupe_key") or "")))
    if not rows:
        return
    db_scope = _active_db_scope(storage)
    if db_scope is not None:
        owner_root, conv_scope = db_scope
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            missing = []
            for row in rows:
                existing = conn.execute(
                    'SELECT thread_id, task_id, dedupe_key FROM conversation_guidance_replies '
                    'WHERE conv_scope=? AND input_id=?',
                    (conv_scope, row[0]),
                ).fetchone()
                if existing is not None and tuple(existing) != row[1:]:
                    raise DataCorruptionError('USER_REPLY_SCOPE_CONFLICT: ACK committed; input scope changed; inspect the original receipt before retry')
                if existing is None:
                    missing.append((conv_scope, *row))
            if missing:
                conn.executemany(
                    'INSERT OR IGNORE INTO conversation_guidance_replies('
                    'conv_scope, input_id, thread_id, task_id, dedupe_key) VALUES(?,?,?,?,?)',
                    missing,
                )
        note_conv_db_mutation(owner_root, conv_scope)
        return
    with closing(_connection(storage)) as connection, connection:
        missing = []
        for row in rows:
            existing = connection.execute('SELECT thread_id, task_id, dedupe_key FROM replies WHERE input_id=?',
                                          (row[0],)).fetchone()
            if existing is not None and existing != row[1:]:
                raise DataCorruptionError('USER_REPLY_SCOPE_CONFLICT: ACK committed; input scope changed; inspect the original receipt before retry')
            if existing is None:
                missing.append(row)
        if missing:
            connection.executemany(
                'INSERT OR IGNORE INTO replies(input_id, thread_id, task_id, dedupe_key) VALUES(?,?,?,?)', missing,
            )


def pending(storage, thread_id, task_id, *, limit=PENDING_REPLY_PAGE_SIZE) -> tuple[str, ...]:
    page_size = max(1, min(int(limit), PENDING_REPLY_PAGE_SIZE))
    db_scope = _active_db_scope(storage)
    if db_scope is not None:
        owner_root, conv_scope = db_scope
        obs_marked = is_conv_table_marked(owner_root, observations_table_marker(conv_scope))
        flags = query_conv_turn_flags(owner_root, conv_scope, obs_marked=obs_marked)
        if not flags.has_pending_replies:
            return ()
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            rows = tuple(conn.execute(
                'SELECT input_id, dedupe_key FROM conversation_guidance_replies '
                'WHERE conv_scope=? AND thread_id=? AND task_id=? AND delivery_committed=0 '
                'ORDER BY rowid LIMIT ?',
                (conv_scope, thread_id, task_id, page_size),
            ).fetchall())
        if not rows:
            return ()
    else:
        from ..io.sqlite_pool import open_budgeted_sqlite
        path = storage.guidance_reply_obligations_path
        if not path.exists():
            return ()
        with closing(open_budgeted_sqlite(path, path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as connection:
            rows = tuple(connection.execute(
                'SELECT input_id, dedupe_key FROM replies WHERE thread_id=? AND task_id=? AND delivery_committed=0 ORDER BY rowid LIMIT ?',
                (thread_id, task_id, page_size)))
    from .store_guidance_ledger import GuidanceLedger

    ledger = GuidanceLedger(storage)
    result = []
    for identity, key in rows:
        receipt = ledger.read_receipt(storage.guidance_dedupe_path(key))
        if receipt is None or receipt.entry.guidance_id != identity:
            raise DataCorruptionError('USER_REPLY_RECEIPT_MISSING: delivery not started; pending input has no matching receipt; repair the original ACK before retry')
        # ACK批次已提交但逐条投影尚未完成时，不得提前授权公开回复。
        if receipt.status == 'consumed' and not receipt.reply_delivered:
            result.append(identity)
    return tuple(result)


def settle(storage, thread_id, task_id, input_ids):
    if not input_ids:
        return
    from dataclasses import replace

    from ..gateway_parts.io import write_json_file_atomic
    from .store_guidance_ledger import GuidanceLedger

    ledger = GuidanceLedger(storage)
    db_scope = _active_db_scope(storage)
    if db_scope is not None:
        owner_root, conv_scope = db_scope
        for identity in input_ids:
            with kept_files._borrow_read_connection(owner_root, "user") as read_conn:
                row = read_conn.execute(
                    'SELECT dedupe_key FROM conversation_guidance_replies '
                    'WHERE conv_scope=? AND input_id=? AND thread_id=? AND task_id=?',
                    (conv_scope, identity, thread_id, task_id),
                ).fetchone()
            if row is None:
                continue
            path = storage.guidance_dedupe_path(row[0])
            with ledger.receipt_guard(path):
                receipt = ledger.read_receipt(path)
                if receipt is None or receipt.entry.guidance_id != identity or receipt.status != 'consumed':
                    raise DataCorruptionError('USER_REPLY_RECEIPT_CONFLICT: delivery already committed; consumed input identity changed; repair only the original receipt, do not resend')
                # 已核准原输入身份且真实交付已完成；先单独提交单调事实，补receipt失败不能回滚此标记阻塞下一页。
                with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                    conn.execute(
                        'UPDATE conversation_guidance_replies SET delivery_committed=1 '
                        'WHERE conv_scope=? AND input_id=? AND thread_id=? AND task_id=?',
                        (conv_scope, identity, thread_id, task_id),
                    )
                note_conv_db_mutation(owner_root, conv_scope)
                ledger.write_receipt(path, replace(receipt, reply_delivered=True).to_dict(), writer=write_json_file_atomic)
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                conn.execute(
                    'DELETE FROM conversation_guidance_replies '
                    'WHERE conv_scope=? AND input_id=? AND thread_id=? AND task_id=?',
                    (conv_scope, identity, thread_id, task_id),
                )
            note_conv_db_mutation(owner_root, conv_scope)
        return
    with closing(_connection(storage)) as connection:
        for identity in input_ids:
            row = connection.execute('SELECT dedupe_key FROM replies WHERE input_id=? AND thread_id=? AND task_id=?',
                                     (identity, thread_id, task_id)).fetchone()
            if row is None:
                continue
            path = storage.guidance_dedupe_path(row[0])
            with ledger.receipt_guard(path):
                receipt = ledger.read_receipt(path)
                if receipt is None or receipt.entry.guidance_id != identity or receipt.status != 'consumed':
                    raise DataCorruptionError('USER_REPLY_RECEIPT_CONFLICT: delivery already committed; consumed input identity changed; repair only the original receipt, do not resend')
                # 已核准原输入身份且真实交付已完成；先记单调事实，补receipt失败不能阻塞下一页。
                with connection:
                    connection.execute('UPDATE replies SET delivery_committed=1 WHERE input_id=? AND thread_id=? AND task_id=?',
                                       (identity, thread_id, task_id))
                ledger.write_receipt(path, replace(receipt, reply_delivered=True).to_dict(), writer=write_json_file_atomic)
            with connection:
                connection.execute('DELETE FROM replies WHERE input_id=? AND thread_id=? AND task_id=?',
                                   (identity, thread_id, task_id))
        connection.execute('PRAGMA incremental_vacuum(8)')
