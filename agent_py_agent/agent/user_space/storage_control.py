"""存储切换的私有进度。只有注册域和显式回导写入；进度本身不授予退源或交接权限。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .owner_state import Domain


@dataclass(frozen=True)
class Entry:
    """域组提供唯一激活入口和退源授权方。授权方必须核实重交的旧凭据，不得据路径签权。"""
    domains: tuple[Domain, ...]
    activate: Callable
    proof_for: Callable
    eligible: Callable


# 只有代码评审能开放域；不读取配置、环境变量或磁盘上的域名来决定。
ENABLED: tuple[Entry, ...] = ()

REASONS = {
    "disabled": "没有启用迁移域，保持原布局。",
    "not_started": "尚未进行首次盘点，等待维护。",
    "ready": "本片已通过运行时盘点。",
    "old_runtime_alive": "仍有旧运行时，退出后自动复查。",
    "unattributed": "存在未归属的解释器，补齐启动见证后复查。",
    "identity_changed": "运行时身份变化，等待重新盘点。",
    "visibility_unknown": "无法读取运行时身份或发布记录，等待复查。",
    "inventory_gap": "安装或进程清单不完整，暂不激活。",
    "cursor_unavailable": "进度不可核实，需先恢复本机进度库。",
    "owner_page_incomplete": "用户目录分页未完成，下片继续。",
    "main_required": "本地主用户尚未确认升代，暂停其他用户。",
    "idle": "没有可迁移的旧件，等待域通知。",
    "busy": "正在写入，下片重排该用户。",
    "delta_pending": "仍有源增量，下片重新导入。",
    "source_invalid": "来源格式无效，等待所属域修正。",
    "source_unverified": "来源未核实，等待所属域确认。",
    "RETIRE_SOURCE_REAPPEARED": "旧件重新出现，重新导入后申请新凭据。",
    "RETIRE_SOURCE_CHANGED": "旧件已变化，重新导入后申请新凭据。",
    "RETIRE_PROOF_CHANGED": "退源凭据待核对，沿用原凭据重试。",
    "RETIRE_LOCK_BUSY": "旧写者尚未退出，沿用原凭据重试。",
    "RETIRE_BUDGET_EXHAUSTED": "本片预算用尽，沿用原凭据重试。",
    "RETIRE_ASIDE_UNVERIFIED": "暂存件无法核实，停止自动清理，等待所属域核验。",
    "LOCAL_STORE_FTS_DOWNGRADE_PENDING": "全文索引降级尚未完成，暂不切换。",
    "activation_failed": "域核验未通过，保留记录，等待所属域确认。",
    "handoff_pending": "导回尚未交接，请保持停写并由新版续办。",
    "handed_off": "已恢复原代际并记录交接。",
}
DISCOVERY = {"ready", "old_runtime_alive", "unattributed", "identity_changed",
             "visibility_unknown", "inventory_gap"}
RETRY = {"busy", "delta_pending", "RETIRE_SOURCE_REAPPEARED", "RETIRE_SOURCE_CHANGED",
         "RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY", "RETIRE_BUDGET_EXHAUSTED"}


def domains():
    return tuple(domain for entry in ENABLED for domain in entry.domains)


def _path(home):
    return Path(home) / "system" / "storage-control.sqlite3"


@contextmanager
def ledger(home):
    """独立进度库；不在业务回调、进程盘点或文件回导期间持有写事务。"""
    from ..io.readonly_sqlite import _projection_directory, _regular_file_stat, _verify_sidefiles
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import ensure_private_sqlite_birth
    from .owner_state import _configure, _identity

    path = _path(home)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid_home")
    # 只为新目录建私有权限，绝不修窄旧安装的 0755 父目录。
    with _projection_directory(path.parent, read_only=True, require_private_directory=False) as (base, verify):
        try:
            os.mkdir(path.parent.name, 0o700, dir_fd=base)
            os.fsync(base)
        except FileExistsError:
            pass
        verify()
    with _projection_directory(path, read_only=True, require_private_directory=False) as (fd, verify):
        born = ensure_private_sqlite_birth(path, parent_fd=fd)
        main = _regular_file_stat(path, require_owner=True)

        def check():
            verify()
            current = _regular_file_stat(path, require_owner=True)
            if not current or stat.S_IMODE(current.st_mode) != 0o600 or _identity(current) != _identity(main):
                raise ValueError("progress_changed")
            _verify_sidefiles(path)

        check()
        with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True,
                                          before_connect=check, timeout=0)) as db:
            check()
            _configure(db, born)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS results(owner TEXT PRIMARY KEY,kind TEXT NOT NULL,
                          outcome TEXT NOT NULL,reason TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS totals(kind TEXT,outcome TEXT,n INTEGER NOT NULL,
                          PRIMARY KEY(kind,outcome)) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS queue(owner TEXT UNIQUE, proofs TEXT NOT NULL)""")
            yield db
            check()


def read(db, key, default=None):
    row = db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
    return default if row is None else json.loads(row[0])


def write(db, key, value):
    db.execute("INSERT OR REPLACE INTO control VALUES(?,?)", (key, json.dumps(value)))


@contextmanager
def snapshot(home):
    from ..io.readonly_sqlite import readonly_sqlite_connection

    path = _path(home)
    try:
        path.lstat()
    except FileNotFoundError:
        yield None
        return
    with readonly_sqlite_connection(path, blocking=False, require_private_directory=False,
                                    stable_wal_snapshot=True) as db:
        db.execute("BEGIN")
        yield db


def has_pending(db):
    return db.execute("SELECT 1 FROM control WHERE key='pending'").fetchone() is not None


def pending(home):
    with snapshot(home) as db:
        return db is not None and has_pending(db)


def bucket(code):
    if code == "ready":
        return "activated"
    if code in RETRY or code == "idle":
        return "dormant"
    return "failed"


def record(db, owner, code):
    kind = "local" if owner == "local/main" else "feishu"
    old = db.execute("SELECT outcome FROM results WHERE owner=?", (owner,)).fetchone()
    if old:
        db.execute("UPDATE totals SET n=n-1 WHERE kind=? AND outcome=?", (kind, old[0]))
    db.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?)", (owner, kind, bucket(code), code))
    db.execute("""INSERT INTO totals VALUES(?,?,1) ON CONFLICT(kind,outcome)
                  DO UPDATE SET n=n+1""", (kind, bucket(code)))


def status(home):
    """状态只读固定数目的计数器；绝不输出目录游标中的用户编号、进程标识或异常原文。"""
    names = [d.name for d in domains()]
    counts = {k: dict(activated=0, dormant=0, failed=0) for k in ("local", "feishu")}
    reason, discovery = ("not_started" if names else "disabled"), "not_started"
    cursor = dict(main_checked=False, done=False, visited=0)
    try:
        if home is not None:
            with snapshot(home) as db:
                if db is not None:
                    row = read(db, "progress", {})
                    if row.get("discovery") in DISCOVERY:
                        discovery = row["discovery"]
                    if has_pending(db):
                        reason = "handoff_pending"
                    elif names and row:
                        reason = row["reason"] if row["reason"] in REASONS else "cursor_unavailable"
                    for key in ("main_checked", "done"):
                        cursor[key] = row.get(key) is True
                    n = row.get("visited")
                    cursor["visited"] = n if type(n) is int and n >= 0 else 0
                    for kind, outcome, total in db.execute("SELECT kind,outcome,n FROM totals LIMIT 6"):
                        if kind in counts and outcome in counts[kind] and type(total) is int and total >= 0:
                            counts[kind][outcome] = total
    except (OSError, ValueError, RuntimeError, sqlite3.Error, AttributeError, TypeError, KeyError):
        reason = "cursor_unavailable"
    return {"enabled_domains": names, "cursor": cursor, "discovery": discovery, "reason": reason,
            "message": REASONS[reason], "counts": counts}


def status_line(data):
    cursor = data["cursor"]
    counts = " ".join(f"{kind}={r['activated']}/{r['dormant']}/{r['failed']}"
                      for kind, r in data["counts"].items())
    return (f"存储切换 域={','.join(data['enabled_domains']) or '-'} "
            f"游标={cursor['visited']} 本地={int(cursor['main_checked'])} 完成={int(cursor['done'])} "
            f"盘点={data['discovery']} 已激活/休眠/失败 {counts} {data['reason']}：{data['message']}")


# 在完成整次启动盘点之前、未知的户、另一个进程及任何一次注册表变化均走精确路径。
_routes = None


def needs_route(root, domain):
    route = _routes
    return (route is None or route[0] != os.getpid() or route[1] is not ENABLED
            or root not in route[2] or domain.name in route[3])


def _runtime_sidefiles(path, observe):
    # SQLite 可在正常读写间隙撤下辅助文件；只容许确知缺席或同属主的可信普通件。
    for suffix in ("-wal", "-shm", "-journal"):
        info = observe(path.with_name(path.name + suffix), require_owner=True)
        if info is not None and info.st_mode & 0o022:
            raise PermissionError("runtime_sidefile_unverified")


@contextmanager
def runtime_snapshot(path):
    """旧运行库可读但不得由组或其他用户写入；不更改父目录和文件的既有权限。"""
    from ..io.readonly_sqlite import (
        _projection_directory,
        _regular_file_stat,
        readonly_sqlite_connection,
    )

    def identity():
        info = _regular_file_stat(path, require_owner=True)
        if info is None or info.st_mode & 0o022:
            raise PermissionError("runtime_unverified")
        _runtime_sidefiles(path, _regular_file_stat)
        return info.st_dev, info.st_ino

    with _projection_directory(path, read_only=True, require_private_directory=False) as (_, verify):
        expected = identity()
        with readonly_sqlite_connection(path, require_private_directory=False, stable_wal_snapshot=True) as db:
            db.execute("BEGIN")
            yield db
        verify()
        if identity() != expected:
            raise ValueError("runtime_changed")


def _inventory_row(root):
    from ..io.readonly_sqlite import (
        _projection_directory,
        _regular_file_stat,
        readonly_sqlite_connection,
    )
    from ..runtime_db.schema import runtime_db_path
    from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
    from . import owner_state as state

    runtime = runtime_db_path(root)
    path = root / "owner_state.sqlite3"
    with _projection_directory(path, read_only=True, require_private_directory=False) as (_, verify):
        exists = _regular_file_stat(path, require_owner=True) is not None
        if _regular_file_stat(runtime, require_owner=True) is None:
            if exists:
                raise ValueError("missing_runtime")
            verify()
            return ()
        with runtime_snapshot(runtime) as db:
            raised = storage_headers(db)[1]
            marks = dict(db.execute("SELECT key,value FROM metadata WHERE key IN (?,?,?)",
                                    (state._WITNESS, state._PREPARE, EXPORT_TOKEN_KEY)))
        verify()
        if not exists and not marks and not raised:
            return ()
        if set(marks) != {state._WITNESS} or not exists:
            raise ValueError("witness_unknown")
        with state._owner(root) as owner:
            ticket = state._read_ticket(owner)
            if not ticket or not ticket.published or ticket.epoch != marks[state._WITNESS]:
                raise ValueError("witness_unknown")
            owner.state_file(ticket)
            with readonly_sqlite_connection(path, require_private_directory=False, stable_wal_snapshot=True) as db:
                if db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
                    raise ValueError("witness_unknown")
                rows = db.execute("SELECT domain,state,epoch FROM meta LIMIT 513").fetchall()
                if len(rows) > 512 or any(epoch != ticket.epoch for _, _, epoch in rows):
                    raise ValueError("inventory_gap")
                owner.state_file(ticket)
                owner.check()
                return tuple(name for name, phase, _ in rows if raised or phase != "exported")


def startup_inventory(home, stop):
    """只在网关起动阶段调用，分批消费同一发现投影。超预算或中断时不授予旧路由。"""
    import logging

    from ..owner_wake_discovery import discover_owner_home_page

    global _routes
    _routes = None
    known = set()
    registered = {d.name for d in domains()}
    exact = set(registered)
    owners = Path(home) / "owners"
    main = owners / "local/main"
    after = None
    try:
        for index in range(512):
            if stop.is_set():
                return
            page = discover_owner_home_page(owners, after_cursor=after, limit=64)
            if page.incomplete:
                break
            roots = [t.home_dir for t in page.targets]
            if not index:
                roots.insert(0, main)
            for root in roots:
                if stop.is_set():
                    return
                exact.update(_inventory_row(root))
                known.add(root)
            after = page.next_cursor
            if after is None:
                if exact - registered:
                    logging.getLogger(__name__).warning("STORAGE_UNREGISTERED_MOVED_DOMAIN")
                _routes = (os.getpid(), ENABLED, frozenset(known), frozenset(exact))
                return
    except Exception:
        pass
    logging.getLogger(__name__).warning("STORAGE_ROUTE_INVENTORY_UNVERIFIED")
