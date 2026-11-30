# LLM: SDK导入先固定已签run上下文；每次取句柄复核清单且仅复制已冻结绑定，SQLite语义authorizer保持，不代替内核沙箱。
# 模块用途: 以不可篡改合同提供逻辑代号句柄和参数化SQLite查询。
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath

from ..assets.datasource_store import (
    DatasourceConnectionSpec,
    DatasourcePublicSummary,
    open_sqlite,
    require_gated_database,
    secret_values,
    shared_writer_gate,
)
from .datasource_runtime import current_datasource_bindings
from .models import (
    SCRIPT_OUTPUT_PROTOCOL_VERSION as SCRIPT_OUTPUT_PROTOCOL_VERSION,
)
from .models import (
    SCRIPT_WORK_CONTEXT_SCHEMA_VERSION,
    DeliveryIntent,
    ScriptWorkContext,
    ScriptWorkContextError,
)

# 可信bootstrap在用户代码之前导入SDK；宿主无run环境时不创建或缓存空上下文。
current_datasource_bindings()

_NOT_DECLARED = 'DATASOURCE_NOT_DECLARED_IN_SCRIPT_CONTRACT'
_READ_ONLY = 'DATASOURCE_READ_ONLY_VIOLATION'
_READ_ACTIONS = frozenset(getattr(sqlite3, name) for name in (
    'SQLITE_SELECT', 'SQLITE_READ', 'SQLITE_FUNCTION', 'SQLITE_RECURSIVE', 'SQLITE_TRANSACTION', 'SQLITE_SAVEPOINT'))
_MUTATING_START = re.compile(r'\A(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)*(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|VACUUM|REINDEX|ANALYZE)\b', re.I | re.S)

WORK_CONTEXT_ENV = 'MY_AGENT_SCRIPT_WORK_CONTEXT_JSON'
WORK_CONTEXT_FILE_ENV = 'MY_AGENT_SCRIPT_WORK_CONTEXT_FILE'
# 脚本工作上下文 JSON 的最大字节数。
_MAX_WORK_CONTEXT_BYTES = 64 * 1024


def get_work_context() -> ScriptWorkContext:
    """解析宿主注入的显式视图；缺失失败，不以脚本临时 cwd 猜业务根。"""
    inline = os.environ.get(WORK_CONTEXT_ENV)
    source = os.environ.get(WORK_CONTEXT_FILE_ENV)
    if inline is None and source is None:
        raise ScriptWorkContextError('SCRIPT_WORK_CONTEXT_MISSING')
    try:
        if inline is not None and source is not None:
            raise ValueError('ambiguous source')
        if source is not None:
            path = Path(source)
            if not path.is_absolute():
                raise ValueError('absolute context source required')
            with path.open('rb') as stream:
                raw = stream.read(_MAX_WORK_CONTEXT_BYTES + 1)
        else:
            raw = inline.encode('utf-8')
        if len(raw) > _MAX_WORK_CONTEXT_BYTES:
            raise ValueError('context too large')
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('schema_version') != SCRIPT_WORK_CONTEXT_SCHEMA_VERSION:
            raise ValueError('invalid context schema')
        return ScriptWorkContext(workspace_root=Path(data['workspace_root']), scratch_dir=Path(data['scratch_dir']),
                                 run_id=data.get('run_id', ''), task_id=data.get('task_id', ''),
                                 effective_path_scope=data['effective_path_scope'])
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise ScriptWorkContextError('SCRIPT_WORK_CONTEXT_INVALID') from None


def resolve_workspace_path(relative_path: str, *, write: bool = False) -> Path:
    """仅解析，不创建文件；同时检查真实工作区和原读写范围，包括符号链接目标。"""
    if (not isinstance(relative_path, str) or not relative_path or relative_path != relative_path.strip()
            or any(ord(c) < 32 for c in relative_path) or Path(relative_path).is_absolute()
            or PureWindowsPath(relative_path).drive or relative_path.startswith(('~', '\\'))
            or '..' in relative_path.replace('\\', '/').split('/') or type(write) is not bool):
        raise ScriptWorkContextError('SCRIPT_WORKSPACE_PATH_INVALID')
    context = get_work_context()
    try:
        path = (context.workspace_root / relative_path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise ScriptWorkContextError('SCRIPT_WORKSPACE_PATH_INVALID') from None
    if not path.is_relative_to(context.workspace_root):
        raise ScriptWorkContextError('PATH_OUTSIDE_WORKSPACE')
    roots = context.effective_path_scope['write_roots' if write else 'read_roots']
    if not any(path.is_relative_to(root) for root in roots):
        raise ScriptWorkContextError('PATH_SCOPE_VIOLATION')
    return path


def emit_delivery_request(message: str = '', output_refs: tuple[str, ...] = (), *, request_key: str) -> DeliveryIntent:
    """构造不可变意向，无 IO 或隐式队列；同 key 同输入得到相同值，由宿主按原 run 幂等受理。"""
    return DeliveryIntent(request_key=request_key, message=message, output_refs=output_refs)


# LLM: 公共句柄只展示脱敏规格，秘密及内部规格不进入repr；不能由句柄绕过query_sql的声明门。
# 类用途: 描述当前脚本已授权的数据源，不直接暴露原生可写Connection。
@dataclass(frozen=True)
class DatasourceHandle:
    datasource_id: str
    kind: str
    read_only: bool
    _spec: DatasourceConnectionSpec = field(repr=False)
    _secret: dict = field(default_factory=dict, repr=False)
    # 仅由签名冻结绑定复制的写者复核事实；query_sql 总是按代号重新取句柄，不接受外部构造的值。
    _control: dict | None = field(default=None, repr=False)

    # LLM: 独立安全投影同时提供排序凭据键名，实际值仍仅用于脱敏，不进入公开config。
    # 函数用途: 查看连接摘要和凭据字段名称，不返回凭据正文。
    @property
    def config(self):
        return DatasourcePublicSummary(self._spec, has_secret=bool(self._secret),
                                       resolved_secrets=secret_values(self._secret), credential_keys=self._secret.keys())


# LLM: 只为构造单次句柄复制只读JSON绑定；不把缓存内部容器直接交给可变options或句柄，不能反向修改授权快照。
# 函数用途: 将深度冻结的映射/tuple转成独立的普通JSON容器。
def _copy_binding(value):
    if isinstance(value, Mapping):
        return {key: _copy_binding(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_copy_binding(item) for item in value]
    return value


# LLM: 每次先复核签名快照，ID/访问合同门保持；仅从只读绑定复制句柄，不信任磁盘中后来改写的权限。
# 函数用途: 解析本run合同允许的独立数据源句柄。
def get_datasource(datasource_id: str) -> DatasourceHandle:
    bindings = current_datasource_bindings()
    if datasource_id not in bindings:
        raise PermissionError(_NOT_DECLARED)
    row = bindings[datasource_id]
    if row['spec'] is None:
        raise KeyError('DATASOURCE_NOT_FOUND')
    if row['access'] not in ('read', 'read_write'):
        raise PermissionError('DATASOURCE_INVALID_CONTRACT')
    spec = DatasourceConnectionSpec(**_copy_binding(row['spec']))
    if spec.datasource_id != datasource_id:
        raise PermissionError('DATASOURCE_RUNTIME_ID_MISMATCH')
    return DatasourceHandle(datasource_id, spec.kind, spec.read_only or row['access'] == 'read', spec,
                            _copy_binding(row['secret']), _copy_binding(row.get('control')))


# LLM: 只读句柄与内存库不需要物理闸门；可写文件库缺少签发事实时失败关闭，不退回无协调写入。
# 函数用途: 为一次SQL选择共享写者闸门。
def _writer_gate(handle):
    if handle.read_only or handle._spec.database_path == ':memory:':
        return nullcontext()
    if not handle._control:
        raise PermissionError('DATASOURCE_WRITER_GATE_UNAVAILABLE')
    return shared_writer_gate(handle._control)


# LLM: 原生SQLite在编译SQL时逐动作检查，读合同只允许读动作；ATTACH/扩展加载/路径PRAGMA即使read_write也不能越出绑定。
# 类用途: 对实际执行的SQL施加只读和表白名单约束。
class _SqlAuthorization:
    # LLM: 单次查询独享拒绝原因，不跨查询缓存权限判断。
    # 函数用途: 初始化本次查询的授权上下文。
    def __init__(self, handle):
        self.handle, self.denied = handle, ''
        self.read_only_statement = True

    # LLM: 返回SQLite原生允许/拒绝码；不解析摘要、不把未知写动作当只读，拒绝原因留给统一异常出口。
    # 函数用途: 检查每个SQLite语义动作。
    def __call__(self, action, first, second, database, trigger):
        if action not in _READ_ACTIONS:
            self.read_only_statement = False
            if self.handle.read_only:
                return self._deny(_READ_ONLY)
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) or action == sqlite3.SQLITE_FUNCTION and (second or '').lower() in ('load_extension', 'readfile', 'writefile') or action == sqlite3.SQLITE_PRAGMA and (first or '').lower() in ('writable_schema', 'temp_store_directory', 'data_store_directory'):
            return self._deny('DATASOURCE_SQL_SCOPE_VIOLATION')
        if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            allowed = self.handle._spec.allowed_tables
            if allowed and first not in allowed:
                return self._deny('DATASOURCE_TABLE_NOT_ALLOWED')
        return sqlite3.SQLITE_OK

    # LLM: 保留第一次拒绝码，后续SQLite异常统一转换成同一权限异常。
    # 函数用途: 记录授权拒绝并返回原生拒绝值。
    def _deny(self, code):
        self.denied = self.denied or code
        return sqlite3.SQLITE_DENY


# 工作流 SQL 查询或导出一次允许返回的最大行数。
_SQL_MAX_ROWS = 1024
# 工作流 SQL 查询允许传入以及对外导出的一次最大字节预算。
_SQL_MAX_BYTES = 1024 * 1024
# 工作流 SQL 查询单次可用的最长执行时间。
_SQL_MAX_SECONDS = 2.0


class SqlQueryLimitExceeded(ValueError):
    """一次性查询超限。可继续读取的查询应在同一个分页作用域中消费。"""

    def __init__(self, reason, *, rows_read, bytes_read, read_only):
        self.code = 'DATASOURCE_SQL_RESULT_LIMIT'
        self.reason = reason
        self.rows_read = rows_read
        self.bytes_read = bytes_read
        self.outcome = 'not_started' if read_only else 'rolled_back'
        can_page = read_only and reason in ('rows', 'bytes')
        self.continuation = {'method': 'query_sql_pages', 'restart': True} if can_page else None
        if can_page:
            next_action = '改用 with query_sql_pages(datasource_id, sql, params) as pages，从第一页消费'
        elif read_only:
            next_action = '收窄 SELECT 的列或范围，再重查；已关闭本次游标'
        else:
            next_action = '用有界语句降低每次返回的行数/字节，再核对写入事务后重试'
        super().__init__(f'{self.code}: {reason}，已读取 {rows_read} 行/{bytes_read} 字节，'
                         f'数据库副作用={self.outcome}。{next_action}。')


@dataclass(frozen=True)
class SqlQueryPage:
    """作用域内同一 SQLite 快照的一页，后续页通过迭代器读取。"""

    rows: list[dict[str, object]]
    bytes_read: int


def _check_sql(handle, sql, params):
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError('DATASOURCE_SQL_REQUIRED')
    if handle.read_only and _MUTATING_START.match(sql):
        raise PermissionError(_READ_ONLY)
    if handle.kind != 'sqlite':
        raise NotImplementedError('DATASOURCE_SQL_DRIVER_UNSUPPORTED')
    if params is not None and (not isinstance(params, (Mapping, Sequence)) or isinstance(params, (str, bytes))):
        raise ValueError('DATASOURCE_SQL_INVALID_PARAMS')


def _row_bytes(row, columns_bytes):
    # 以 UTF-8 和原始 BLOB 计量，固定计入数值槽及每列字典入口。
    return columns_bytes + sum(len(value.encode('utf-8')) if isinstance(value, str) else
                               len(value) if isinstance(value, bytes) else 8 for value in row)


def _page_limits(max_rows, max_bytes, timeout):
    if type(max_rows) is not int or not 1 <= max_rows <= _SQL_MAX_ROWS:
        raise ValueError('max_rows 必须为 1 到 1024 的整数')
    if type(max_bytes) is not int or not 1 <= max_bytes <= _SQL_MAX_BYTES:
        raise ValueError('max_bytes 必须为 1 到 1048576 的整数')
    if type(timeout) not in (int, float) or not 0 < timeout <= _SQL_MAX_SECONDS:
        raise ValueError('timeout 必须为大于 0 且不超过 2 秒的数值')


@contextmanager
def _query_cursor(handle, sql, params, *, timeout):
    _check_sql(handle, sql, params)
    authorizer = _SqlAuthorization(handle)
    deadline = time.monotonic() + timeout
    with _writer_gate(handle), closing(open_sqlite(handle._spec, read_only=handle.read_only)) as conn:
        if handle._control:
            require_gated_database(handle._spec.database_path, handle._control)
        # busy_timeout 约束锁等待，progress_handler 约束编译/计算/取结果。
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        conn.execute(f'PRAGMA busy_timeout={remaining_ms}')
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _SQL_MAX_BYTES)
        conn.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        conn.set_authorizer(authorizer)
        try:
            with conn, closing(conn.execute(sql, params if params is not None else ())) as cursor:
                yield cursor, deadline, authorizer.read_only_statement
        except sqlite3.DatabaseError as exc:
            if authorizer.denied:
                raise PermissionError(authorizer.denied) from None
            reason = ('row_bytes' if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_TOOBIG
                      else 'timeout' if time.monotonic() >= deadline else None)
            if reason:
                raise SqlQueryLimitExceeded(reason, rows_read=0, bytes_read=0,
                                            read_only=authorizer.read_only_statement) from exc
            raise


def _sql_pages(cursor, deadline, max_rows, max_bytes, *, read_only):
    if not cursor.description:
        return
    columns = tuple(item[0] for item in cursor.description)
    columns_bytes = sum(len(name.encode('utf-8')) + 8 for name in columns)
    rows, size = [], 0
    while True:
        if time.monotonic() >= deadline:
            raise SqlQueryLimitExceeded('timeout', rows_read=len(rows), bytes_read=size, read_only=read_only)
        row = cursor.fetchone()
        if row is None:
            break
        weight = _row_bytes(row, columns_bytes)
        if weight > max_bytes:
            raise SqlQueryLimitExceeded('row_bytes', rows_read=len(rows), bytes_read=size, read_only=read_only)
        if rows and size + weight > max_bytes:
            yield SqlQueryPage(rows, size)
            rows, size = [], 0
            if time.monotonic() >= deadline:
                raise SqlQueryLimitExceeded('timeout', rows_read=0, bytes_read=0, read_only=read_only)
        rows.append(dict(zip(columns, row)))
        size += weight
        if len(rows) == max_rows:
            yield SqlQueryPage(rows, size)
            rows, size = [], 0
    if rows:
        yield SqlQueryPage(rows, size)


@contextmanager
def query_sql_pages(datasource_id: str, sql: str, params: Sequence[object] | Mapping[str, object] | None = None,
                    *, max_rows: int = 256, max_bytes: int = _SQL_MAX_BYTES,
                    timeout: float = _SQL_MAX_SECONDS) -> Iterator[Iterator[SqlQueryPage]]:
    """在 with 块中分页读取同一快照。退出块或发生异常后关闭游标及连接。

    可写绑定也以只读连接打开；需要写入的单条事务使用 query_sql。
    继续取页时按原截止时间核对，包括调用方处理前一页所用时间；停止读取时应退出 with 块。
    """
    _page_limits(max_rows, max_bytes, timeout)
    handle = replace(get_datasource(datasource_id), read_only=True)
    with _query_cursor(handle, sql, params, timeout=timeout) as (cursor, deadline, _):
        with closing(_sql_pages(cursor, deadline, max_rows, max_bytes, read_only=True)) as pages:
            yield pages


def query_sql(datasource_id: str, sql: str, params: Sequence[object] | Mapping[str, object] | None = None) -> list[dict[str, object]]:
    """执行一次有界查询；只读大结果可改用 query_sql_pages，超限写事务回滚。"""
    handle = get_datasource(datasource_id)
    with _query_cursor(handle, sql, params, timeout=_SQL_MAX_SECONDS) as (cursor, deadline, read_only):
        if not cursor.description:
            return []
        columns = tuple(item[0] for item in cursor.description)
        columns_bytes = sum(len(name.encode('utf-8')) + 8 for name in columns)
        rows, size = [], 0
        while True:
            if time.monotonic() >= deadline:
                raise SqlQueryLimitExceeded('timeout', rows_read=len(rows), bytes_read=size, read_only=read_only)
            row = cursor.fetchone()
            if row is None:
                return rows
            weight = _row_bytes(row, columns_bytes)
            reason = 'rows' if len(rows) >= _SQL_MAX_ROWS else 'bytes' if size + weight > _SQL_MAX_BYTES else None
            if reason:
                raise SqlQueryLimitExceeded(reason, rows_read=len(rows), bytes_read=size, read_only=read_only)
            rows.append(dict(zip(columns, row)))
            size += weight
