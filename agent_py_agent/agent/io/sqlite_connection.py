# LLM: SQLite 的 in_transaction 不覆盖未结束 SELECT；弱跟踪游标。归还只结束语句、释放读锁，不做 checkpoint：
#   WAL 由各库的维护策略收口；换库路径在代次 EX 与排空证明下先删侧车（S2-8）。
# 模块用途: 为可复用连接提供可证明的语句清理，归还时释放 WAL 读锁。

from __future__ import annotations

import sqlite3
from weakref import WeakSet

# S2-8：不是活跃 WAL 的硬上限；长读者挡住回绕时 WAL 仍会变大，健康快照的 wal_bytes_top 对超过它的库告警。
# runtime.db 与 local.db 的 WAL 在回绕（重置）时截到这个大小。
SQLITE_JOURNAL_SIZE_LIMIT_BYTES = 32 * 1024 * 1024


def main_table_exists(conn: sqlite3.Connection, name: str) -> bool:
    """按原拼写只核对主库表，跳过视图和临时库，不逐页读取 sqlite_master。"""
    return conn.execute(
        "SELECT 1 FROM pragma_table_list(?) WHERE schema='main' AND type<>'view' AND name=? LIMIT 1",
        (name, name),
    ).fetchone() is not None


# LLM: 仅消费 SQLite 异常的原生数值主码，缺码不解析文案；供只读重试与结构故障诊断共用。
# 函数用途: 保留数据库错误码和类别，不推断业务是否执行或重建数据库。
def sqlite_error_details(error: BaseException, *, include_cleanup: bool = True) -> dict[str, object]:
    details: dict[str, object] = {}
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", None)
        primary = code & 0xFF if type(code) is int else None
        if code == sqlite3.SQLITE_IOERR_SHORT_READ:
            # 要读的那一页在文件末尾之外：文件被截短了（大正文的后续页才会这样报）。这和坏页是一回事，再等也读不到。
            primary = sqlite3.SQLITE_CORRUPT
        category = {5: "busy", 6: "locked", 11: "structural", 26: "structural"}.get(primary, "other")
        name = getattr(error, "sqlite_errorname", None)
        details = {"exception_type": type(error).__name__, "sqlite_errorcode": code if type(code) is int else None,
                   "sqlite_primary_code": primary, "sqlite_errorname": name if isinstance(name, str) else None,
                   "category": category}
    cleanup = getattr(error, "sqlite_cleanup_error", None) if include_cleanup else None
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    if isinstance(error, RuntimeDatabaseDeferred):
        details.update(status=error.status, error_code=error.code, reason=error.reason)
    if isinstance(cleanup, sqlite3.Error) and cleanup is not error:
        secondary = sqlite_error_details(cleanup, include_cleanup=False)
        details.setdefault("exception_type", type(error).__name__)
        details["cleanup_error"] = secondary
        # 业务首因仍原样保留；清理已证明库损坏时，不能再按先前 BUSY 重试。
        if secondary.get("category") == "structural":
            details["category"] = "structural"
    return details


# LLM: 库的目录页坏了时，SQLite 的报错里会带着坏字节；sqlite3 模块转不出这段文字，抛出来的是解码错误，
#   后面按错误码认坏库、去抢救的地方就都不认得。语句文字和参数都是我们自己写的，坏字节只会来自库里。
# 函数用途: 把这种读不出来的报错还原成带错误码的“库坏了”。
def damaged_beyond_words(error: UnicodeDecodeError) -> sqlite3.DatabaseError:
    damaged = sqlite3.DatabaseError(error.object.decode("utf-8", "replace"))
    damaged.sqlite_errorcode, damaged.sqlite_errorname = sqlite3.SQLITE_CORRUPT, "SQLITE_CORRUPT"
    return damaged


# LLM: 语句异常即使被业务捕获也要留到归还，作用域据此退役连接；事务与参数仍完全交标准库。
#   S3-1：每条语句的热路径显式调用 sqlite3.Cursor 的方法，不经 super（3.14t 下 super 查找在多线程时争用全局锁）。
#   只适用于单继承：MRO 中本类之后必须紧接 sqlite3.Cursor（test_s3_1_tracked_sqlite_mro 普查全部子类）。
# 类用途: 为连接记录本次借用中的语句失败，不解析 SQL 文本。
class _TrackedSQLiteCursor(sqlite3.Cursor):
    # 函数用途: 执行 SQL 并记录失败。
    def execute(self, sql, parameters=()):
        try:
            return sqlite3.Cursor.execute(self, sql, parameters)
        except UnicodeDecodeError as exc:
            damaged = damaged_beyond_words(exc)
            self.connection.record_lease_error(damaged)
            raise damaged from exc
        except BaseException as exc:
            self.connection.record_lease_error(exc)
            raise

    # 函数用途: 执行批量 SQL 并记录失败。
    def executemany(self, sql, parameters):
        try:
            return sqlite3.Cursor.executemany(self, sql, parameters)
        except BaseException as exc:
            self.connection.record_lease_error(exc)
            raise

    # 函数用途: 执行脚本并记录失败。
    def executescript(self, sql):
        try:
            return sqlite3.Cursor.executescript(self, sql)
        except BaseException as exc:
            self.connection.record_lease_error(exc)
            raise


# LLM: 保持 sqlite3.Connection 类型与提交语义；弱引用避免长回合累积游标，清理失败由作用域退役整条连接。
#   S3-1：cursor/close 显式调用 sqlite3.Connection 的方法、不经 super；子类可以把混入类放在本类之前
#   （如容量归还的 _CapacityBoundSqlite），但 MRO 中本类之后必须紧接 sqlite3.Connection。
# 类用途: 记录连接创建的游标，确保下一次借用之前没有未结束语句。
class TrackedSQLiteConnection(sqlite3.Connection):
    _lease_error: BaseException | None = None
    # 停放的连接借出前要核对库头；主文件的大小和时间和上次核对过时一样，就不用再读。
    _header_seen: tuple[int, int, int] | None = None
    # 打开前最低的空闲描述符号，库文件多半就开在它附近；找它的描述符时先从这里找。
    _header_fd_near: int | None = None

    # LLM: 继承标准库原构造接口，不引入可变服务参数；首次使用才创建弱集合，不另开连接/事务。
    # 函数用途: 为已打开的物理连接初始化一次语句跟踪状态。
    def _ensure_cursor_tracking(self) -> None:
        if hasattr(self, "_lease_cursors"):
            return
        self._lease_cursors: WeakSet[sqlite3.Cursor] = WeakSet()
        self._lease_error: BaseException | None = None

    # LLM: 首个语句异常即使被业务捕获也保留到归还，作用域只回滚并退役，不重试语句或隐式提交。
    # 函数用途: 标记本次物理连接不能再次借出。
    def record_lease_error(self, error: BaseException) -> None:
        self._ensure_cursor_tracking()
        if self._lease_error is None:
            self._lease_error = error
        if sqlite_error_details(error).get("category") == "structural":
            from ..runtime_db.recovery_guard import record_runtime_corruption

            try:
                record_runtime_corruption(self)
            except Exception as recovery_error:
                object.__setattr__(error, "sqlite_recovery_error", recovery_error)

    def close(self) -> None:
        from ..runtime_db.recovery_guard import release_closed_runtime_connection

        # SQLite 可推迟关闭仍有原生游标的句柄。直接收回原生游标，避免自定义游标的清理错误再次阻断物理关闭。
        cursors = getattr(self, "_lease_cursors", None)
        if cursors:
            for cursor in tuple(cursors):
                sqlite3.Cursor.close(cursor)
            cursors.clear()
        sqlite3.Connection.close(self)
        release_closed_runtime_connection(self)

    # LLM: 即使调用方提供游标工厂也纳入跟踪；游标仍由 SQLite 执行，不改变 SQL 或参数。
    # 函数用途: 创建并登记一条可能占用读锁的语句。
    def cursor(self, factory=None):
        self._ensure_cursor_tracking()
        cursor = sqlite3.Connection.cursor(self, factory or _TrackedSQLiteCursor)
        self._lease_cursors.add(cursor)
        return cursor

    # LLM: 标准库快捷执行会绕过 Python cursor 覆盖，必须显式走登记入口；事务行为不变。
    # 函数用途: 执行单条 SQL 并返回已跟踪游标。
    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    # LLM: 批量执行仍由标准库处理参数与事务，只增加语句归还清理。
    # 函数用途: 执行批量 SQL 并返回已跟踪游标。
    def executemany(self, sql, parameters):
        return self.cursor().executemany(sql, parameters)

    # LLM: 脚本的隐式提交契约仍属标准库，不能由复用模块改写。
    # 函数用途: 执行 SQL 脚本并登记其游标。
    def executescript(self, sql):
        return self.cursor().executescript(sql)

    # LLM: 归还期间关闭所有仍存活游标，包含只读 SELECT；不提交，不做 checkpoint，异常须交给调用方退役连接。
    # 函数用途: 结束本次借用的语句并释放 WAL 读锁。
    def close_lease_cursors(self) -> None:
        self._ensure_cursor_tracking()
        for cursor in tuple(self._lease_cursors):
            cursor.close()
        self._lease_cursors.clear()
