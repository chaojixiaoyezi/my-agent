# LLM: 密码/hash、活跃与输入卡nonce共用原用户行；卡片取消不得改认证事实或另造权限账。
# 模块用途: 持久化个人会话锁及准确输入卡生命周期，SQLite迁移保留既有密码。
"""会话锁状态存储(自洽 SQLite:密码 hash + 私聊最近活跃时间)。

按飞书用户 open_id 建表。连接按操作即用即建(gateway 多线程安全),WAL 提并发。
密码只存 scrypt 散列(见 passwords.py),明文永不落库。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..common.rooted_json_lock import locked_rooted_json_path

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_chat_locks (
    user_id          TEXT PRIMARY KEY,
    password_hash    TEXT,
    last_activity_at REAL NOT NULL DEFAULT 0,
    updated_at       REAL NOT NULL DEFAULT 0
);
"""


_DB_FILENAME = "private_chat_locks.db"
_USERNAME_INDEX = "idx_private_chat_locks_login_username_ci"
_LOGIN_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,31}")
_RESERVED_USERNAMES = frozenset({
    "admin", "main", "root", "system", "local", "feishu", "websoc", "apagent", "auditor", "ingest",
})
_CARD_COLUMNS = {
    "card_nonce": "TEXT NOT NULL DEFAULT ''",
    "card_mode": "TEXT NOT NULL DEFAULT ''",
    "card_status": "TEXT NOT NULL DEFAULT ''",
    "card_expires_at": "REAL NOT NULL DEFAULT 0",
    "card_message_id": "TEXT NOT NULL DEFAULT ''",
    "card_chat_id": "TEXT NOT NULL DEFAULT ''",
    "card_actor_json": "TEXT NOT NULL DEFAULT '{}'",
}
_CREDENTIAL_COLUMNS = {
    "login_username": "TEXT",
    "username_revision": "INTEGER NOT NULL DEFAULT 0",
    "unlock_failure_boot": "TEXT NOT NULL DEFAULT ''",
    "unlock_failures": "INTEGER NOT NULL DEFAULT 0",
    "unlock_failure_monotonic": "REAL NOT NULL DEFAULT 0",
    "unlock_locked_until": "REAL NOT NULL DEFAULT 0",
}
_LOOKUP_USERNAME = """
    SELECT user_id FROM private_chat_locks
    WHERE LOWER(login_username) = ? AND login_username IS NOT NULL AND login_username != ''
"""


@dataclass(frozen=True)
class CredentialSnapshot:
    password_hash: str | None = field(repr=False)
    login_username: str | None
    username_revision: int


# 单次只读查询登录账号名允许传入的用户数。
MAX_LOGIN_USERNAME_LOOKUP_USER_COUNT = 200


class CredentialUpdateError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def normalize_login_username(value: str) -> str:
    """校验飞书登录别名并统一存为小写，与本地用户主键的独立格式兼容。"""
    name = value.strip() if isinstance(value, str) else ""
    if _LOGIN_USERNAME.fullmatch(name) is None:
        raise CredentialUpdateError(
            "INVALID_LOGIN_USERNAME",
            "登录账号名须为 2–32 位 ASCII 字母、数字、点、下划线或连字符，并以字母或数字开头。请修改后重试。",
        )
    name = name.lower()
    if name in _RESERVED_USERNAMES:
        raise CredentialUpdateError("RESERVED_LOGIN_USERNAME", "该登录账号名为保留词，请使用其他名称。")
    return name


def _snapshot(row: sqlite3.Row | None) -> CredentialSnapshot:
    if row is None:
        return CredentialSnapshot(None, None, 0)
    columns = row.keys()
    return CredentialSnapshot(
        row["password_hash"] or None,
        (row["login_username"] or None) if "login_username" in columns else None,
        row["username_revision"] if "username_revision" in columns else 0,
    )


def _unlock_failure_state(row: sqlite3.Row | None, boot_id: str, now: float) -> tuple[int, float]:
    if (
        row is None
        or "unlock_failure_boot" not in row.keys()
        or row["unlock_failure_boot"] != boot_id
        or row["unlock_failure_monotonic"] > now
    ):
        return 0, 0.0
    return row["unlock_failures"], row["unlock_locked_until"]


# LLM: Python标准库sqlite3.Connection.__exit__仅提交或回滚事务而不关闭连接；重写__exit__在with块结束时立即close，防止遗留连接由GC在任意线程异步触发WAL独占锁竞争。
# 类用途: 在with上下文退出时完成事务结算并立即关闭底层SQLite连接。
class _ClosingConnection(sqlite3.Connection):
    # LLM: 先执行父类事务提交/回滚再无条件调用close；使用显式三参数签名满足架构守卫无*args约束，sqlite3重复close幂等。
    # 函数用途: 退出with块时同步关闭SQLite连接并释放文件锁与WAL句柄。
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> bool | None:
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


# LLM: 原密码及活跃行是唯一状态；只读模式禁止建库/迁移并拒绝显式锁等待，写方法仍由SQLite原模式拒绝。
# 类用途: 保存或只读查询同一份个人锁，不将只读或缺库解释成解锁。
class SessionLockStore:
    # LLM: read_only只供原状态查询，不建目录/迁移；默认初始化原样，SQLite ro继续拒任何误用的写方法。
    # 函数用途: 打开原密码库，冷C查询不因构造额外修改共享库。
    def __init__(
        self, db_path: str | Path, *, read_only: bool = False, _existing_only: bool = False,
    ) -> None:
        self._path = str(db_path)
        self._read_only = read_only
        self._existing_only = _existing_only
        self._init_lock = threading.Lock()
        if not read_only:
            if not _existing_only:
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            self._init()

    @classmethod
    def open_existing(cls, root: str | Path, *, read_only: bool = True) -> SessionLockStore:
        """从宿主根打开原私聊锁库，缺库或链接均不创建新库。"""
        home = Path(root).expanduser().absolute()
        _verify_existing_db(home)
        return cls(home / "session_lock" / _DB_FILENAME, read_only=read_only, _existing_only=True)

    # LLM: 密码与输入卡状态共用原用户行；迁移只加UI nonce字段，不改旧hash/活跃事实。
    # 函数用途: 初始化原数据库并迁移卡片生命周期字段，会写数据库。
    def _init(self) -> None:
        # 连接中的缺库修复也使用同一把锁，先连接再持锁避免首次创建时重入死锁。
        with self._connect() as conn, self._init_lock:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(private_chat_locks)")}
            if not (columns.issuperset(_CARD_COLUMNS) and columns.issuperset(_CREDENTIAL_COLUMNS) and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (_USERNAME_INDEX,),
            ).fetchone()):
                self._install(conn)

    # LLM: 只补原密码表及卡片字段，丢失的密码保持未设置，不能据此解锁用户。
    # 函数用途: 在调用者提供的同一连接上安装原schema及幂等迁移。
    def _install(self, conn) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(private_chat_locks)")}
        for name, definition in _CARD_COLUMNS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE private_chat_locks ADD COLUMN {name} {definition}")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(private_chat_locks)")}
        for name, definition in _CREDENTIAL_COLUMNS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE private_chat_locks ADD COLUMN {name} {definition}")
        conn.execute(
            f"""CREATE UNIQUE INDEX IF NOT EXISTS {_USERNAME_INDEX}
               ON private_chat_locks(LOWER(login_username))
               WHERE login_username IS NOT NULL AND login_username != ''"""
        )
        conn.commit()

    # LLM: 只读不创建或探测安装；写连接缺表时在原锁内复查安装，不恢复丢失密码，退出即关闭。
    # 函数用途: 为原状态方法打开对应模式且退出即关闭的SQLite连接。
    def _connect(self) -> sqlite3.Connection:
        from ..io.sqlite_pool import open_budgeted_sqlite
        path = Path(self._path)
        fresh = False
        if not (self._read_only or self._existing_only):
            try:
                fresh = Path(self._path).stat().st_size == 0
            except FileNotFoundError:
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
                fresh = True
        address = self._path
        before_connect = None
        if self._existing_only:
            mode = "ro" if self._read_only else "rw"
            address = f"{path.as_uri()}?mode={mode}"

            def before_connect():
                _verify_existing_db(path.parent.parent)
        elif self._read_only:
            address = path.resolve().as_uri() + "?mode=ro"
        conn = open_budgeted_sqlite(
            self._path, address,
            timeout=0.0 if self._read_only else 10.0,
            uri=self._read_only or self._existing_only,
            before_connect=before_connect,
            factory=_ClosingConnection,
        )
        conn.row_factory = sqlite3.Row
        try:
            if not self._read_only and (fresh or conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_chat_locks'"
            ).fetchone() is None):
                with self._init_lock:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_chat_locks'").fetchone() is None:
                        self._install(conn)
                        logger.warning("SQLITE_SCHEMA_REINSTALLED store=session_lock path=%s", self._path)
        except BaseException:
            conn.close()
            raise
        return conn

    # -- 私聊活跃时间 ------------------------------------------------------------

    # LLM: 只读查询用户最近私聊活跃时间戳，无记录或为0时返回None，不修改数据库。
    # 函数用途: 获取指定用户的最近私聊活跃时间。
    def last_activity(self, user_id: str) -> float | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_activity_at FROM private_chat_locks WHERE user_id = ?", (user_id,)
            ).fetchone()
        return float(row["last_activity_at"]) if row and row["last_activity_at"] else None

    # LLM: 写入或更新用户最近活跃时间与更新时间并立即提交关闭连接，会写SQLite数据库。
    # 函数用途: 记录指定用户的最新私聊活跃时间戳。
    def record_activity(self, user_id: str, *, now: float | None = None) -> None:
        moment = now if now is not None else time.time()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO private_chat_locks (user_id, last_activity_at, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET last_activity_at = excluded.last_activity_at,
                                                      updated_at = excluded.updated_at""",
                (user_id, moment, moment),
            )
            conn.commit()

    # -- 密码 hash --------------------------------------------------------------

    # LLM: 只读查询指定用户的scrypt密码散列，无记录或空串时返回None，查询后立即关闭连接。
    # 函数用途: 读取用户在会话锁库中保存的密码散列字符串。
    def password_hash(self, user_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT password_hash FROM private_chat_locks WHERE user_id = ?", (user_id,)
            ).fetchone()
        return str(row["password_hash"]) if row and row["password_hash"] else None

    # LLM: 基于password_hash判断用户是否已设置非空密码散列，不修改数据库状态。
    # 函数用途: 检查指定用户是否已配置私聊解锁密码。
    def has_password(self, user_id: str) -> bool:
        return bool(self.password_hash(user_id))

    # LLM: 写入或更新用户的scrypt密码散列与活跃时间戳并立即提交关闭连接，会写SQLite数据库。
    # 函数用途: 保存指定用户的新密码散列并刷新活跃时间。
    def set_password_hash(self, user_id: str, password_hash: str, *, now: float | None = None) -> None:
        moment = now if now is not None else time.time()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO private_chat_locks (user_id, password_hash, last_activity_at, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET password_hash = excluded.password_hash,
                                                      updated_at = excluded.updated_at""",
                (user_id, password_hash, moment, moment),
            )
            conn.commit()


    def credential_snapshot(self, user_id: str) -> CredentialSnapshot:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM private_chat_locks WHERE user_id = ?", (user_id,)).fetchone()
        return _snapshot(row)

    def login_username(self, user_id: str) -> str | None:
        return self.credential_snapshot(user_id).login_username

    def login_usernames(self, user_ids: Sequence[str]) -> dict[str, str | None]:
        """以一次只读连接投影当前管理页的账号名，兼容旧库且不取密码列。"""
        if len(user_ids) > MAX_LOGIN_USERNAME_LOOKUP_USER_COUNT:
            raise ValueError("登录账号名单次查询最多 200 位用户。")
        names = dict.fromkeys(user_ids)
        if not names:
            return names
        placeholders = ", ".join("?" for _ in names)
        with self._connect() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(private_chat_locks)")}
            if "user_id" not in columns:
                raise sqlite3.OperationalError("private_chat_locks is missing user_id")
            if "login_username" in columns:
                rows = conn.execute(
                    f"SELECT user_id, login_username FROM private_chat_locks WHERE user_id IN ({placeholders})",  # noqa: S608
                    tuple(names),
                )
                for row in rows:
                    names[row["user_id"]] = row["login_username"] or None
        return names

    def admission_snapshot(self, user_id: str) -> tuple[bool, float | None, str | None]:
        """一次点读同一用户行，避免从不同 SQLite 快照拼接准入状态。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM private_chat_locks WHERE user_id = ?", (user_id,)).fetchone()
        credential = _snapshot(row)
        activity = float(row["last_activity_at"]) if row and row["last_activity_at"] else None
        return bool(credential.password_hash), activity, credential.login_username

    def user_id_for_login_username(self, login_username: str) -> str | None:
        try:
            name = normalize_login_username(login_username)
        except CredentialUpdateError:
            return None
        with self._connect() as conn:
            if self._read_only and not any(
                row[1] == "login_username" for row in conn.execute("PRAGMA table_info(private_chat_locks)")
            ):
                return None
            row = conn.execute(_LOOKUP_USERNAME, (name,)).fetchone()
        return row["user_id"] if row is not None else None

    def write_credentials(
        self,
        user_id: str,
        *,
        expected: CredentialSnapshot | None = None,
        login_username: str | None = None,
        clear_username: bool = False,
        password_hash: str | None = None,
        record_activity: bool = False,
        idle_limit_seconds: int | None = None,
        require_existing: bool = False,
    ) -> CredentialSnapshot:
        """校验原凭证快照、账号名和闲置限时，在同一事务内提交凭证与活跃时间。"""
        if clear_username and login_username is not None:
            raise CredentialUpdateError("INVALID_LOGIN_USERNAME", "请在绑定账号名和清空账号名之间选择一项。")
        name = normalize_login_username(login_username) if login_username is not None else None
        with self._reserve_login_username(name), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM private_chat_locks WHERE user_id = ?", (user_id,)).fetchone()
            current = _snapshot(row)
            if expected is not None and current != expected:
                raise CredentialUpdateError("CREDENTIAL_CHANGED", "凭证已更新，请重新打开账号或解锁卡片后重试。")
            if require_existing and not current.password_hash:
                raise CredentialUpdateError("PASSWORD_NOT_CONFIGURED", "请让用户先在飞书私聊设置解锁密码。")
            moment = time.time()
            last_activity = row["last_activity_at"] if row is not None else 0
            if idle_limit_seconds is not None and last_activity and moment - last_activity > idle_limit_seconds:
                raise CredentialUpdateError("SESSION_LOCKED", "私聊已闲置锁定，请使用解锁卡片完成验证后重试。")
            if name is not None:
                if name.startswith("ou_") and name != user_id and conn.execute(
                    "SELECT 1 FROM private_chat_locks WHERE user_id = ?", (name,),
                ).fetchone():
                    raise CredentialUpdateError("LOGIN_USERNAME_TAKEN", "该登录账号名已被占用，请更换后重试。")
                owner = conn.execute(_LOOKUP_USERNAME, (name,)).fetchone()
                if owner is not None and owner["user_id"] != user_id:
                    raise CredentialUpdateError("LOGIN_USERNAME_TAKEN", "该登录账号名已被占用，请更换后重试。")
            next_name = None if clear_username else (name if name is not None else current.login_username)
            revision = current.username_revision + int(next_name != current.login_username)
            if revision == current.username_revision and password_hash is None and not record_activity:
                return current
            next_hash = password_hash if password_hash is not None else (row["password_hash"] if row is not None else None)
            if record_activity:
                last_activity = moment
            conn.execute(
                """INSERT INTO private_chat_locks
                       (user_id, login_username, username_revision, password_hash, last_activity_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET login_username = excluded.login_username,
                                                      username_revision = excluded.username_revision,
                                                      password_hash = excluded.password_hash,
                                                      last_activity_at = excluded.last_activity_at,
                                                      updated_at = excluded.updated_at""",
                (user_id, next_name, revision, next_hash, last_activity, moment),
            )
            conn.commit()
        return CredentialSnapshot(next_hash or None, next_name, revision)

    def unlock_failure_state(self, user_id: str, *, boot_id: str, now: float) -> tuple[int, float]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM private_chat_locks WHERE user_id = ?", (user_id,)).fetchone()
        return _unlock_failure_state(row, boot_id, now)

    def update_unlock_failure(
        self,
        user_id: str,
        *,
        boot_id: str,
        now: float | Callable[[], float],
        expected: CredentialSnapshot,
        failed: bool,
        next_deadline: Callable[[int], float],
    ) -> bool:
        """由同一密码库串行核验与登记尝试，保护各进程共享的单调退避窗口。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM private_chat_locks WHERE user_id = ?", (user_id,)).fetchone()
            if row is None or not expected.password_hash or _snapshot(row) != expected:
                return False
            moment = now() if callable(now) else now
            if not callable(now) and row["unlock_failure_boot"] == boot_id and row["unlock_failure_monotonic"] > moment:
                # 固定时刻可能比另一进程先采样、后提交，不能覆盖在先结果。
                return False
            count, deadline = _unlock_failure_state(row, boot_id, moment)
            if deadline > moment:
                return False
            if failed:
                count = min(count + 1, 2**63 - 1)
                deadline = next_deadline(count)
            elif row["unlock_failures"]:
                count, deadline = 0, 0.0
            else:
                return True
            conn.execute(
                """UPDATE private_chat_locks
                   SET unlock_failure_boot=?, unlock_failures=?, unlock_failure_monotonic=?, unlock_locked_until=?
                   WHERE user_id=?""",
                (boot_id, count, moment, deadline, user_id),
            )
            return True

    def _reserve_login_username(self, name: str | None):
        if name is None:
            return nullcontext()
        directory = Path(self._path).parent
        return _lock_local_username(directory.parent if directory.name == "session_lock" else directory, name)


def _verify_existing_db(root: Path) -> None:
    parent = open_directory_beneath(root, ("session_lock",), require_dir_fd=True)
    try:
        info = os.stat(_DB_FILENAME, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError("Feishu password database must be a single-link regular file")
    finally:
        os.close(parent)


@contextmanager
def _lock_local_username(root: Path, name: str):
    # 绑定别名与本地用户创建共用同一跨进程锁；探测文件名即可，避免读取账号内容。
    root = root.resolve()
    filename = f"{name}.json"
    try:
        with locked_rooted_json_path(root, ("local_users", filename)):
            parent = open_directory_beneath(root, ("local_users",), require_dir_fd=True)
            try:
                try:
                    os.stat(filename, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise CredentialUpdateError("LOGIN_USERNAME_TAKEN", "该登录账号名已被占用，请更换后重试。")
            finally:
                os.close(parent)
            yield
    except OSError:
        raise CredentialUpdateError(
            "STORE_UNAVAILABLE", "无法核验本地账号目录（STORE_UNAVAILABLE），请联系管理员检查存储后重试。",
        ) from None


__all__ = ["CredentialSnapshot", "CredentialUpdateError", "SessionLockStore", "normalize_login_username"]
