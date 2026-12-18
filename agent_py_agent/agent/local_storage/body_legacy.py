"""只读核对没有长正文表的旧库。结构、登记和来源指纹必须来自同一份视图。"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from ..io.sqlite_header import opened_sqlite_writer_version
from ..io.sqlite_schema import schema_fingerprint
from . import schema_declarations as ddl
from .short_body_schema import projection_layout
from .short_body_ticket import CLOSED_KEY, EXPORT_KEY, SHORT_BODY_CURSOR


def _release_stamp(identity, fts, engine):
    head = (ddl.PRE_BODY_BASE_SQL, ddl._EVENTS_IDENTITY_SQL) if identity else (ddl.PRE_BODY_BASE_SQL,)
    return schema_fingerprint((*head, ddl._TASK_REGISTRY_SQL, ddl._CONTROL_PLANE_SQL,
                               ddl._RUNTIME_GATE_LEDGER_SQL, ddl._TOOL_OPERATIONS_SQL, ddl._LOCAL_MIGRATION_SQL,
                               ddl._TOOL_OPERATION_COLUMN_SQL, fts, ddl._FTS_TABLE_SQL, ddl._FTS_DROP_SQL,
                               ddl._FTS_SCHEMA_VERSION, ddl._FTS_TOKENIZE, engine, ddl._LOCAL_STATE_SQL,
                               ddl._FTS_REBUILD_PENDING_KEY, ddl._FTS_SCHEMA_VERSION_KEY))


# 1117 在事件身份之前；1203、1208 与 1217.1 使用后一套声明。这里保留实际发布/已核对的
# 戳，即使另一次写操作已改变主库头，也不丢失已知来源。本构建与其他可见写库构建使用同一公式。
_KNOWN_ENGINES = frozenset(("3.50.4", "3.53.1", "3.54.1", sqlite3.sqlite_version))
_STAMPS = {_release_stamp(identity, fts, engine): identity for identity in (False, True)
           for fts in (False, True) for engine in _KNOWN_ENGINES}


# 只有影子副本能保存经同一事务、旧声明和完整结构核对过的构建号；它不是启用或所有权标志。
_WRITER_KEY = "sqlite_schema_fingerprint_writer_hint"
_VERSION = re.compile(r"3\.(?:0|[1-9][0-9]{0,2})\.(?:0|[1-9][0-9]{0,2})")


def _engine_matches(stamp, identity, engine):
    return (isinstance(engine, str) and _VERSION.fullmatch(engine) is not None
            and any(_release_stamp(identity, fts, engine) == stamp for fts in (False, True)))


def _stamped(conn, stamp, identity, writer_hint):
    if stamp in _STAMPS:
        return _STAMPS[stamp] == identity
    if not isinstance(stamp, str) or re.fullmatch("[0-9a-f]{64}", stamp) is None:
        return False

    if _engine_matches(stamp, identity, writer_hint):
        return True
    saved = conn.execute("SELECT value FROM main.metadata WHERE key=? "
                         "AND typeof(value)='text' AND length(CAST(value AS BLOB))<=9", (_WRITER_KEY,)).fetchone()
    if saved and _engine_matches(stamp, identity, saved[0]):
        return True
    main = conn.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
    build = opened_sqlite_writer_version(Path(main[0])) if main and main[0] else None
    return build != writer_hint and _engine_matches(stamp, identity, build)


def _declarations():
    groups = (ddl.PRE_BODY_BASE_SQL, ddl._TASK_REGISTRY_SQL, ddl._CONTROL_PLANE_SQL,
              ddl._RUNTIME_GATE_LEDGER_SQL, ddl._TOOL_OPERATIONS_SQL)
    for group in groups:
        for statement in group:
            text = statement.strip().replace(" IF NOT EXISTS ", " ", 1)
            matched = re.match(r"CREATE (?:UNIQUE )?(TABLE|INDEX) (\w+)", text)
            if matched:
                yield matched[2], matched[1].lower(), text


# 由历史源生成普通表和索引的完整核对清单。FTS 虚表的内部物理表随 SQLite 变化，
# VACUUM 的候选还会暂时重命名 FTS，均不作为正文代次的证据。
_CORE = tuple(_declarations())
_CORE_ARGS = tuple(x for entry in _CORE for x in entry)
_CORE_SQL = ("SELECT count(*) FROM main.sqlite_schema WHERE (name,type,sql) IN (VALUES "
             + ",".join("(?,?,?)" for _ in _CORE) + ")")
# ALTER ADD COLUMN 可把最后几列写在同一行，ALTER RENAME 会给目标表名加引号。
# 只忽略串外空白和这个已发布的改名；字面值、约束、列序、索引和表达式仍逐 token 相同。
_TOKEN = re.compile(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|[a-zA-Z_][a-zA-Z_0-9]*|[0-9]+|<>|\S""")


def _tokens(sql):
    return tuple("legacy_agent_runs" if v == '"legacy_agent_runs"' else v for v in _TOKEN.findall(sql))


_EXPECTED = {(name, kind): _tokens(sql) for name, kind, sql in _CORE}
_NAMES = tuple(row[0] for row in _CORE)
_SLOW_SQL = ("SELECT name,type,sql FROM main.sqlite_schema WHERE name IN ("
             + ",".join("?" for _ in _NAMES) + ") AND length(CAST(sql AS BLOB))<=?")
_MAX_CORE_DDL = max(len(row[2].encode()) for row in _CORE) * 2


def _core_matches(conn):
    if conn.execute(_CORE_SQL, _CORE_ARGS).fetchone()[0] == len(_CORE):
        return True
    seen = {(name, kind): _tokens(sql) for name, kind, sql in conn.execute(_SLOW_SQL, (*_NAMES, _MAX_CORE_DDL))}
    return seen == _EXPECTED


def known_pre_body(conn, *, enrolled_short=False, writer_hint=None):
    """不开户、不重盖章、不读正文。短件清单只可供已验票的导回调用者使用。"""
    return conn.in_transaction and _known_pre_body_in(conn, enrolled_short=enrolled_short, writer_hint=writer_hint)


def _known_pre_body_in(conn, *, enrolled_short=False, writer_hint=None):
    # 调用方已持同一快照（普通读事务，或仅供影子核对的 SQLite 保存点）。
    # 部分表、额外的同名对象以及预留命名空间中的新格式都不是“两个表都不存在”。
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE lower(name) GLOB 'ls_body*' "
                    "OR lower(tbl_name) GLOB 'ls_body*' LIMIT 1").fetchone() is not None:
        return False
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='metadata' AND type='table' AND sql=?",
                        (_CORE[0][2],)).fetchone():
        return False
    if conn.execute("SELECT 1 FROM main.metadata WHERE key GLOB 'ls_body*' OR "
                    "(key GLOB 'local_store_short_body*' AND key NOT IN (?,?,?)) LIMIT 1",
                    (SHORT_BODY_CURSOR, CLOSED_KEY, EXPORT_KEY)).fetchone() is not None:
        return False
    layout = projection_layout(conn)
    if (layout != ({"maintenance_short_bodies"} if enrolled_short else set())
            or conn.execute("SELECT 1 FROM main.sqlite_schema WHERE "
                            "(lower(name) GLOB 'maintenance_short_bod*' "
                            "OR lower(tbl_name) GLOB 'maintenance_short_bod*') "
                            "AND name NOT IN ('maintenance_short_bodies','maintenance_short_body_due',"
                            "'maintenance_short_body_due_at') LIMIT 1").fetchone() is not None):
        return False
    rows = dict(conn.execute("""
        SELECT key, CASE key
          WHEN 'sqlite_schema_fingerprint' THEN CASE WHEN typeof(value)='text' AND length(value)=64 THEN value ELSE '' END
          WHEN ? THEN typeof(value)='text' AND length(value)=32 AND value NOT GLOB '*[^0-9a-f]*'
          WHEN ? THEN typeof(value)='text' AND substr(value,1,1) BETWEEN '1' AND '9' AND value NOT GLOB '*[^0-9]*'
          WHEN 'task_registry_enabled' THEN value='true' ELSE 1 END
        FROM main.metadata WHERE key IN (?,?,'sqlite_schema_fingerprint','task_registry_enabled',?,?,?)
        """, (ddl.EVENTS_DB_IDENTITY_KEY, ddl.LOCAL_DB_EPOCH_KEY, ddl.LOCAL_DB_EPOCH_KEY,
              ddl.EVENTS_DB_IDENTITY_KEY, SHORT_BODY_CURSOR, EXPORT_KEY, CLOSED_KEY)))
    active = rows.keys() & {SHORT_BODY_CURSOR, EXPORT_KEY, CLOSED_KEY}
    if enrolled_short:
        if active not in ({SHORT_BODY_CURSOR}, {SHORT_BODY_CURSOR, EXPORT_KEY}):
            return False
    elif active:
        return False
    if not rows.get("task_registry_enabled") or rows.get(ddl.LOCAL_DB_EPOCH_KEY, 1) != 1:
        return False
    identity = rows.get(ddl.EVENTS_DB_IDENTITY_KEY)
    if identity is not None and (not identity or ddl.LOCAL_DB_EPOCH_KEY not in rows):
        return False
    stamp = rows.get("sqlite_schema_fingerprint")
    if stamp is None:
        # 无指纹时，不把“两张表缺失的较新库”猜成旧库。1117 的完整布局没有事件身份；
        # 1203+ 的未盖章库与不完整的现行库不可辨，需保留明确拒绝。
        recognized = not enrolled_short and identity is None
    else:
        recognized = _stamped(conn, stamp, identity is not None, writer_hint)
    return recognized and _core_matches(conn)


def verified_pre_body_writer(conn, writer_hint):
    """单一事务：版本只能用来重算历史指纹，匹配的完整物理结构和原库身份仍不可缺。"""
    if not writer_hint or writer_hint in _KNOWN_ENGINES:
        return None
    # 观察连接可能只转发 SQL。保存点既能独立固定只读快照，也不会提交调用方已有的事务。
    conn.execute("SAVEPOINT ls_body_writer_check")
    try:
        if not _known_pre_body_in(conn, writer_hint=writer_hint):
            return None
        row = conn.execute("SELECT value FROM main.metadata WHERE key='sqlite_schema_fingerprint' "
                           "AND typeof(value)='text' AND length(CAST(value AS BLOB))=64").fetchone()
        if (row and row[0] not in _STAMPS
                and any(_engine_matches(row[0], identity, writer_hint) for identity in (False, True))):
            return writer_hint
        return None
    finally:
        conn.execute("RELEASE ls_body_writer_check")


def keep_verified_shadow_writer_hint(conn, original_hint):
    """只有原库先验过、本候选再次验过且尚未更改代次，才记录可忽略的旧格式提示。"""
    if original_hint and conn.in_transaction and verified_pre_body_writer(conn, original_hint):
        conn.execute(ddl._LOCAL_STATE_SQL, (_WRITER_KEY, original_hint))
