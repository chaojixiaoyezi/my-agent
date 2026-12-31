"""存储切换的私有进度。只有注册域和显式回导写入；进度本身不授予退源或交接权限。"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..io.sqlite_scope import (
    DamagedProjection,
    raise_projection_damage,
    rebuild_damaged_projection,
    sqlite_reported_damage,
)
from . import CoreStateMigration
from .owner_state import LOCAL_STORE_SHORT_BODY
from .run_workspace import export_task_cards

if TYPE_CHECKING:
    from .owner_state import Domain


@dataclass(frozen=True)
class Entry:
    """域组提供唯一激活入口和退源授权方。授权方必须核实重交的旧凭据，不得据路径签权。"""
    domains: tuple[Domain, ...]
    activate: Callable
    proof_for: Callable | None
    eligible: Callable
    prepare: Callable | None = None
    handoff: tuple[Callable, ...] = ()


def _workspace_pass(layout):
    from . import LocalStoreMigration

    return LocalStoreMigration.prepare(layout)


def _workspace_eligible(root, *, work=None):
    from . import LocalStoreMigration

    return LocalStoreMigration.eligible(root, work=work)


def _activate_workspaces(root, *, ready, proof_for, deadline_s, work):
    from . import LocalStoreMigration

    return LocalStoreMigration.activate(root, ready=ready, proof_for=proof_for, deadline_s=deadline_s, work=work)


# 只有代码评审能开放域；不读取配置、环境变量或磁盘上的域名来决定。
ENABLED: tuple[Entry, ...] = (
    Entry(CoreStateMigration.domains, CoreStateMigration.activate, CoreStateMigration.proof_for,
          CoreStateMigration.eligible, handoff=(export_task_cards,)),
    Entry((LOCAL_STORE_SHORT_BODY,), _activate_workspaces, None, _workspace_eligible, _workspace_pass),
)

# 进度库只存代码；状态文案不显示安装路径、异常原文或其他用户身份。
PERMISSION_DENIED = "OWNER_STATE_PERMISSION_DENIED"
REASONS = {
    "disabled": "系统未启用存储切换，继续使用原布局。",
    "not_started": "系统将自动开始首次检查。",
    "ready": "系统已完成本轮检查。",
    "old_runtime_alive": "旧版本仍在运行，系统稍后自动复查。",
    "unattributed": "有程序的来源尚未确认，系统会自动复查。",
    "identity_changed": "运行程序已变化，系统会重新检查。",
    "visibility_unknown": "系统暂时无法核实运行版本，会自动复查。",
    "inventory_gap": "程序清单还不完整，系统将重新检查。",
    "cursor_unavailable": "系统暂时无法核实进度，会保留记录并复查。",
    "updating": "系统正在更新进度，稍后会自动刷新。",
    "owner_page_incomplete": "用户清单尚未查完，系统会继续检查。",
    "main_required": "系统将先核实本机主用户，再处理其他用户。",
    "idle": "暂时没有旧文件要迁移，系统会定期检查。",
    "busy": "文件正在写入，系统稍后会自动重试。",
    "OWNER_STATE_READ_BUSY": "状态库正在更新，系统会自动重试。",
    "delta_pending": "来源有更新，系统将继续导入。",
    "source_invalid": "来源格式暂时无法识别，系统会保留原件并复查。",
    "source_unverified": "来源尚未核实，系统会保留原件并复查。",
    "RETIRE_SOURCE_REAPPEARED": "旧文件重新出现，系统会重新导入并确认。",
    "RETIRE_SOURCE_CHANGED": "旧文件有更新，系统会重新导入并确认。",
    "RETIRE_PROOF_CHANGED": "文件记录有变化，系统会重新核对。",
    "RETIRE_LOCK_BUSY": "旧文件仍在使用，系统会自动重试。",
    "RETIRE_BUDGET_EXHAUSTED": "本轮时间已到，系统会从断点继续。",
    "RETIRE_CHECK_UNVERIFIED": "旧文件的清理结果未确认，系统会保留原件并复查。",
    "RETIRE_RECHECK_REQUIRED": "旧文件检查暂时中断，系统会自动重试。",
    "RETIRE_ASIDE_UNVERIFIED": "暂存文件尚未核实，系统会保留文件并复查。",
    "LOCAL_STORE_FTS_DOWNGRADE_PENDING": "系统正在调整全文索引，完成后会自动复查。",
    "LOCAL_STORE_PROJECTION_PENDING": "系统正在生成索引，完成后会自动复查。",
    "LOCAL_STORE_INVENTORY_INCOMPLETE": "工作区较多，系统会保留原件并继续检查。",
    "LOCAL_STORE_WORKSPACE_CHANGED": "工作区与上次检查时不一致，系统会保留原件并重新核对。",
    "LOCAL_STORE_FENCE_NOT_READY": "工作区运行版本待确认，系统会自动复查。",
    "LOCAL_STORE_OWNER_GENERATION_REQUIRED": "当前用户的存储版本正在确认，系统会自动重试。",
    "LOCAL_STORE_MAIN_GENERATION_REQUIRED": "主用户的存储版本正在确认，系统会自动重试。",
    "LOCAL_STORE_UNMANAGED": "工作区的归属尚未核实，系统会保留原件并定期复查。",
    "LOCAL_STORE_NOT_ACTIVATED": "工作区的切换尚未确认，系统会保留原件并定期复查。",
    "LOCAL_STORE_OWNER_WITNESS_REQUIRED": "当前用户的状态库尚未确认，系统会定期复查。",
    "LOCAL_STORE_MUTATION_GATE_UNAVAILABLE": "系统暂时无法确认写入状态，会保留正文并复查。",
    "LOCAL_STORE_ACTIVATION_UNAVAILABLE": "工作区检查尚未完成，系统会重新检查。",
    "LOCAL_STORE_ACTIVATION_RETRY": "工作区繁忙或读取中断，系统会保留原件并重试。",
    "LOCAL_STORE_ACTIVATION_HELD": "系统会复查暂时无法核实的工作区，其他工作区照常处理。",
    "LOCAL_STORE_RETIRE_UNAVAILABLE": "短正文尚未核实，系统会保留原件并复查。",
    "LOCAL_STORE_GENERATION_CHANGED": "工作区版本有变化，系统会重新检查。",
    "LOCAL_STORE_REGISTRATION_PENDING": "工作区登记尚未完成，系统会自动复查。",
    "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE": "系统暂时无法读取引用来源，会自动复查。",
    "MEMORY_RETENTION_PIN_SOURCE_CHANGED": "引用来源有更新，系统会重新核对。",
    "MEMORY_RETENTION_CANDIDATES_UNREADABLE": "系统暂时无法读取候选引用，会自动复查。",
    "references_pending": "引用清单尚未核完，系统会保留正文并继续检查。",
    "legal_hold": "内容仍在保留期内，系统会保留原件并定期复查。",
    "more": "本轮已完成，系统会继续处理剩余正文。",
    "yielded": "系统先处理更急的工作，稍后会从断点继续。",
    "foreground": "系统正优先处理前台请求，空闲时会继续。",
    "RETIRE_SIDECAR_CHANGED": "写入标记缺失或有变化，系统会保留原件并复查。",
    "RETIRE_PARENT_CHANGED": "来源目录有变化，系统会保留原件并复查。",
    "RETIRE_ASIDE_FOREIGN": "暂存文件归属不明，系统会保留原件并复查。",
    "RETIRE_ASIDE_INVALID": "暂存文件格式异常，系统会保留原件并复查。",
    "RETIRE_ASIDE_UNVERSIONED": "暂存文件版本不明，系统会保留原件并复查。",
    "RETIRE_MERGED_IMAGE_CHANGED": "状态有更新，系统会重新核对来源和最新记录。",
    "RETIRE_MERGED_IMAGE_UNVERIFIED": "状态与写入记录不一致，系统会保留原件并复查。",
    "RETIRE_SOURCE_KEPT": "写入记录不连续，系统已保留原件，不再清理。",
    PERMISSION_DENIED: "旧文件可由同组或他人写入，或其归属未核实，本户维护已暂停；系统保留原件，管理员可决定是否安排核查。",
    "OWNER_STATE_EXPORT_SOURCE_INCOMPLETE": "导回的文件还不完整，系统会保留已有记录并复查。",
    "OWNER_STATE_EXPORT_DELETE_UNCONFIRMED": "文件缺少已有记录，系统会保留原记录并复查。",
    "OWNER_STATE_EXPORT_PENDING": "存储正在导回，系统会在交接后继续检查。",
    "OWNER_STATE_REUPGRADE_REQUIRED": "存储版本正在切换，系统会重新确认。",
    "OWNER_STATE_REV_CONFLICT": "记录同时有更新，系统会重新读取。",
    "OWNER_STATE_SOURCE_CHANGED": "来源有变化，系统会重新读取。",
    "OWNER_STATE_NOT_CONFIRMED": "状态库登记尚未完成，系统会自动重试。",
    "RETIRE_NOT_CONFIRMED": "旧文件的登记尚未完成，系统会自动重试。",
    "RETIRE_NOT_IMPORTED": "导入结果尚未确认，系统会重新检查。",
    "generation_pending": "存储版本尚未确认，系统会自动重试。",
    "activation_interrupted": "存储处理暂时中断，系统会自动重试。",
    "activation_db_unavailable": "状态库尚未核实，系统会保留记录并复查。",
    "activation_io_unavailable": "文件暂时不可用，系统会保留原件并复查。",
    "activation_unverified": "切换结果尚未核实，系统会保留记录并复查。",
    "activation_failed": "上次存储检查未完成，系统会保留记录并复查。",
    "handoff_pending": "存储仍在交接，系统会保留当前进度。",
    "handed_off": "系统已恢复原存储版本并记录交接。",
}
# 按处置分组，仍保留具体拒绝代码；结构或授权未核实的状态只延期复查，不连续重放。
for _codes, _message in (
    (("OWNER_STATE_GENERATION_LOCK_NOT_PRIVATE", "OWNER_STATE_IDENTITY_CHANGED", "OWNER_STATE_NOT_PRIVATE",
      "OWNER_STATE_MISSING_WITH_WITNESS", "OWNER_STATE_WITNESS_MISSING", "OWNER_STATE_WITNESS_CONFLICT",
      "OWNER_STATE_WITNESS_DB_CHANGED", "OWNER_STATE_WITNESS_DB_MISSING", "OWNER_STATE_BIRTH_INCONSISTENT",
      "OWNER_STATE_LAYOUT_OR_EPOCH_MISMATCH"), "状态库身份或版本尚未核实，系统会保留记录并复查。"),
    (("CORE_STATE_DUPLICATE_FIELD", "CORE_STATE_OBJECT_REQUIRED", "CORE_STATE_INVALID_ROW", "CORE_STATE_PARENT_MISSING",
      "CORE_STATE_ROUNDTRIP_MISMATCH", "CORE_STATE_WRONG_SOURCE", "CORE_STATE_SOURCE_CONFLICT",
      "OWNER_STATE_DELETE_UNCONFIRMED", "OWNER_STATE_DIGEST_MISMATCH", "OWNER_STATE_INVALID_PATCH",
      "OWNER_STATE_INVALID_ROW", "OWNER_STATE_ROW_CONFLICT", "OWNER_STATE_ROW_MISMATCH",
      "OWNER_STATE_ROW_LIMIT_OR_DUPLICATE", "OWNER_STATE_SOURCE_LIMIT", "OWNER_STATE_SOURCE_INVALID",
      "OWNER_STATE_SOURCE_UNVERIFIED", "OWNER_STATE_SOURCE_OVERLAP", "OWNER_STATE_SOURCE_DB_MISSING",
      "OWNER_STATE_SNAPSHOT_UNAVAILABLE", "OWNER_STATE_WAL_UNAVAILABLE"),
     "来源或内容尚未核实，系统会保留原件并复查。"),
    (("RETIRE_EXCLUSIVE_RENAME_UNAVAILABLE", "RETIRE_LOCKLESS_WRITER", "RETIRE_MANIFEST_MISSING",
      "RETIRE_NAME_CONFLICT", "RETIRE_PHASE_CONFLICT", "RETIRE_PROOF_MISSING", "RETIRE_SHARED_SOURCE",
      "RETIRE_SOURCE_MISSING", "RETIRE_UNSAFE_LEAF", "RETIRE_UNSUPPORTED_SOURCE", "RETIRE_WRITER_UNPROVEN"),
     "旧文件的清理条件尚未确认，系统会保留原件并复查。"),
):
    REASONS.update(dict.fromkeys(_codes, _message))
REASONS = {code: text if code == PERMISSION_DENIED else text.removesuffix("。") + "，无需操作。"
           for code, text in REASONS.items()}
DISCOVERY = frozenset({
    "ready", "old_runtime_alive", "unattributed", "identity_changed", "visibility_unknown", "inventory_gap",
})
# 仅给延期复查留队，不把未核实的原件当成瞬态错误重放。
RECHECK = frozenset({"LOCAL_STORE_ACTIVATION_HELD"})
RETRY = frozenset({
    "RETIRE_RECHECK_REQUIRED", "activation_interrupted", "generation_pending",
    "OWNER_STATE_EXPORT_PENDING", "OWNER_STATE_REUPGRADE_REQUIRED", "OWNER_STATE_REV_CONFLICT",
    "OWNER_STATE_SOURCE_CHANGED", "OWNER_STATE_NOT_CONFIRMED", "RETIRE_NOT_CONFIRMED", "RETIRE_NOT_IMPORTED",
    "LOCAL_STORE_OWNER_GENERATION_REQUIRED", "LOCAL_STORE_MAIN_GENERATION_REQUIRED",
    "LOCAL_STORE_ACTIVATION_RETRY", "OWNER_STATE_READ_BUSY", "more", "yielded", "foreground",
    "references_pending", "LOCAL_STORE_FENCE_NOT_READY",
    "LOCAL_STORE_PROJECTION_PENDING", "LOCAL_STORE_FTS_DOWNGRADE_PENDING", "LOCAL_STORE_REGISTRATION_PENDING",
    "MEMORY_RETENTION_PIN_SOURCE_CHANGED", "busy", "delta_pending", "RETIRE_SOURCE_REAPPEARED", "RETIRE_SOURCE_CHANGED",
    "RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY", "RETIRE_BUDGET_EXHAUSTED", "RETIRE_MERGED_IMAGE_CHANGED",
})


# 本地短正文先切换、后整理旧文件：能走到这些代号，说明看得到的库都已经切换，只差旧文件还没整理完。
_SWITCHED = frozenset({
    "LOCAL_STORE_PROJECTION_PENDING", "references_pending", "MEMORY_RETENTION_PIN_SOURCE_CHANGED",
    "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE", "MEMORY_RETENTION_CANDIDATES_UNREADABLE",
    "more", "yielded", "foreground",
})


def domains():
    return tuple(domain for entry in ENABLED for domain in entry.domains)


def _path(home):
    return Path(home) / "system" / "storage-control.sqlite3"


# 函数用途: 首写和换库使用同一张控制表。
def _control_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY, value TEXT NOT NULL)")


# 函数用途: 换库后从主户重新盘点，不能沿用旧队列的迁移凭据。
def _rebuild(damage):
    from .owner_state import _configure

    handoff = []

    # 函数用途: 交接批次和回执不能靠重新发现补齐。绕开坏索引，在发表前原样保存仍能读到的记录。
    def restore(source, target):
        _configure(target, True)
        _control_table(target)
        retained = []
        try:
            source.execute("PRAGMA trusted_schema=OFF")
            if source.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='control'").fetchone():
                retained.extend(source.execute(
                    "SELECT key,value FROM control NOT INDEXED WHERE key IN ('pending','handoff')"
                ))
        except sqlite3.DatabaseError as error:
            if not sqlite_reported_damage(error):
                raise
            handoff.append("unreadable")
        with target:
            target.executemany("INSERT INTO control VALUES(?,?)", retained)
        handoff.extend(key for key, _ in retained)

    kept = rebuild_damaged_projection(damage.path, damage.error, lambda: {"source": "owner_storage_ledgers"},
                                      expected_identity=damage.identity, initialize_projection=restore)
    if kept is not None:
        logging.getLogger(__name__).warning("STORAGE_CONTROL_DAMAGED kept_as=%s reason=%s handoff=%s",
                                            kept, damage.error, handoff)


# 函数用途: 语句才碰到坏页时，先退旧库再按新库的进度写本拍结果。
def write_step(home, apply):
    try:
        with ledger(home) as db:
            return apply(db)
    except DamagedProjection as damage:
        _rebuild(damage)
    with ledger(home) as db:
        return apply(db)


# 函数用途: 入队索引出错时事务已回滚，只把当前通知写进新库。
def enqueue(home, sql, values):
    # 函数用途: 提交成功才返回入队行数。
    def insert(db):
        with db:
            return db.execute(sql, values).rowcount

    return write_step(home, insert)


@contextmanager
def ledger(home):
    """独立进度库；不在业务回调、进程盘点或文件回导期间持有写事务。"""
    with ExitStack() as stack:
        try:
            db = stack.enter_context(_open_ledger(home))
        except DamagedProjection as damage:
            _rebuild(damage)
            db = stack.enter_context(_open_ledger(home))
        yield db


# 函数用途: 在原目录和文件核验下开库，先关报错连接，再让上层处理损坏。
@contextmanager
def _open_ledger(home):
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
        db = None
        try:
            db = open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, before_connect=check, timeout=0)
            check()
            _configure(db, born)
            db.execute("PRAGMA trusted_schema=OFF")
            _control_table(db)
            db.execute("""CREATE TABLE IF NOT EXISTS results(owner TEXT PRIMARY KEY,kind TEXT NOT NULL,
                          outcome TEXT NOT NULL,reason TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS totals(kind TEXT,outcome TEXT,n INTEGER NOT NULL,
                          PRIMARY KEY(kind,outcome)) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS queue(owner TEXT UNIQUE, proofs TEXT NOT NULL)""")
            # 随结果一起清空（包括导回交接），不把前一轮的延时或凭据带给新版本。
            db.execute("""CREATE TABLE IF NOT EXISTS owner_rechecks(
                          owner TEXT PRIMARY KEY REFERENCES results(owner) ON DELETE CASCADE,
                          due REAL, delay INTEGER NOT NULL, proofs TEXT NOT NULL) WITHOUT ROWID""")
            db.execute("CREATE INDEX IF NOT EXISTS owner_rechecks_due ON owner_rechecks(due) WHERE due IS NOT NULL")
            db.execute("CREATE INDEX IF NOT EXISTS owner_rechecks_start ON owner_rechecks(due-delay)")
            yield db
            check()
        except sqlite3.DatabaseError as error:
            raise_projection_damage(path, main, error, db)
        finally:
            if db is not None:
                db.close()


def read(db, key, default=None):
    row = db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
    return default if row is None else json.loads(row[0])


def write(db, key, value):
    # 版本盘点未通过时，连续几拍可能得到完全相同的进度。只在写事务内与现值比较。
    db.execute("""INSERT INTO control VALUES(?,?) ON CONFLICT(key)
                  DO UPDATE SET value=excluded.value WHERE control.value<>excluded.value""",
               (key, json.dumps(value)))


@contextmanager
def snapshot(home, *, readonly_shm=False):
    from ..io.readonly_sqlite import readonly_sqlite_connection

    path = _path(home)
    try:
        path.lstat()
    except FileNotFoundError:
        yield None
        return
    with readonly_sqlite_connection(path, blocking=False, require_private_directory=False,
                                    stable_wal_snapshot=True, readonly_shm=readonly_shm) as db:
        db.execute("BEGIN")
        yield db


def has_pending(db):
    return db.execute("SELECT 1 FROM control WHERE key='pending'").fetchone() is not None


def pending(home):
    with snapshot(home, readonly_shm=True) as db:
        if db is None:
            if not _state_absent(_path(home)):
                raise ValueError("progress_changed")
            return False
        return has_pending(db)


def bucket(code):
    if code == "ready":
        return "activated"
    if code in RETRY or code in RECHECK or code in {"idle", "not_started", "legal_hold", "RETIRE_SOURCE_KEPT", "updating"}:
        return "dormant"
    return "failed"


def record(db, owner, code, details):
    kind = "local" if owner == "local/main" else "feishu"
    write(db, "domains:" + owner, details)
    old = db.execute("SELECT outcome,reason,kind FROM results WHERE owner=?", (owner,)).fetchone()
    if old == (bucket(code), code, kind):
        # 原 REPLACE 会级联清掉上一拍的复查预约，调用方随后按新期限登记。
        db.execute("DELETE FROM owner_rechecks WHERE owner=?", (owner,))
        return
    if old:
        db.execute("UPDATE totals SET n=n-1 WHERE kind=? AND outcome=?", (kind, old[0]))
    db.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?)", (owner, kind, bucket(code), code))
    db.execute("""INSERT INTO totals VALUES(?,?,1) ON CONFLICT(kind,outcome)
                  DO UPDATE SET n=n+1""", (kind, bucket(code)))


_LABELS = {"core_maintenance": "维护状态", "core_retention_cursor": "续扫进度",
           "core_decision_hour": "决策计数", "local_store_short_body": "本地短正文"}


def _domain_rows(db, owner, names):
    if db is None or not db.execute("SELECT 1 FROM results WHERE owner=?", (owner,)).fetchone():
        return {}
    raw = read(db, "domains:" + owner, {})
    return {name: code for name, code in raw.items() if name in names and code in REASONS}


def _permission_recheck(db, owner):
    # 按当前户主键读取；due=NULL 表示已排队，不造一个时间。
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='owner_rechecks'").fetchone():
        # 只读旧进度库：保留已记录的拒因，但缺少排期不能造一个时间。
        return db.execute("SELECT NULL FROM results WHERE owner=? AND outcome='failed' AND reason=?",
                          (owner, PERMISSION_DENIED)).fetchone()
    return db.execute("""SELECT c.due FROM results r LEFT JOIN owner_rechecks c ON c.owner=r.owner
                         WHERE r.owner=? AND r.outcome='failed' AND r.reason=?""",
                      (owner, PERMISSION_DENIED)).fetchone()


def _recheck_time(row):
    if row is not None and type(row[0]) in (int, float) and math.isfinite(row[0]):
        try:
            return time.strftime("下次自动复查约 %H:%M。", time.localtime(row[0]))
        # absent: 时间戳超出本机 localtime 能表示的范围：没有可显示的复查时刻，只影响提示文字
        except (OSError, ValueError, OverflowError):
            pass
    return ""


def _permission_message(home, row):
    # 这里仅展示既有结果；正常复查不会改文件权限，也不把数据目录发给对话里的用户。
    return REASONS[PERMISSION_DENIED] + _recheck_time(row)


def _details(names, saved, reason, messages):
    result = {}
    for name in names:
        code = saved.get(name, reason)
        message = "已完成本轮迁移。" if code == "ready" else messages.get(code, REASONS[code])
        shown = bucket(code)
        if name == LOCAL_STORE_SHORT_BODY.name and code in _SWITCHED:
            shown, message = "activated", "旧正文还在整理。" + message
        result[name] = {"state": shown, "reason": code, "message": message}
    return result


def owner_status_line(home):
    """只读已认证用户的固定键，不在会话路径盘点目录或汇总其他用户。"""
    if home is None or not getattr(home, "root", None) or not getattr(home, "owner_id", None):
        return ""
    data = status(home.root, owner=home.owner_id, include_totals=False)
    return render_domains(data)


def render_domains(data):
    labels = {"activated": "已激活", "dormant": "待处理", "failed": "暂停"}

    def label(item):
        if item["reason"] == "RETIRE_SOURCE_KEPT":
            return "保留"
        state = labels[item["state"]]
        # 特定工作区的暂停原因未必等于总览原因；文本和 JSON 均保留该子域已经核实的码。
        return f"{state}（{item['reason']}）" if item["reason"] in {PERMISSION_DENIED, "LOCAL_STORE_WORKSPACE_CHANGED"} else state

    return "\n".join(f"存储 · {_LABELS.get(name, name)}：{label(item)}，{item['message']}"
                     for name, item in data["domains"].items())


def status(home, *, owner="local/main", include_totals=True):
    """状态只读固定数目的计数器；绝不输出目录游标中的用户编号、进程标识或异常原文。"""
    names = [d.name for d in domains()]
    saved = {}
    messages = {}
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
                    handoff = has_pending(db)
                    if handoff:
                        reason = "handoff_pending"
                    elif names and row:
                        reason = row["reason"] if row["reason"] in REASONS else "cursor_unavailable"
                    if names and not handoff and row.get("domains") == [[d.name, d.layout_version] for d in domains()]:
                        saved = _domain_rows(db, owner, names)
                    codes = {reason, *saved.values()}
                    if PERMISSION_DENIED in codes:
                        messages[PERMISSION_DENIED] = _permission_message(home, _permission_recheck(db, owner))
                    if "main_required" in codes and (main := _permission_recheck(db, "local/main")) is not None:
                        messages["main_required"] = ("本机主用户因旧文件权限未通过，须先核实主用户，再处理其他用户。"
                                                     + _recheck_time(main))
                    for key in ("main_checked", "done"):
                        cursor[key] = row.get(key) is True
                    n = row.get("visited")
                    cursor["visited"] = n if type(n) is int and n >= 0 else 0
                    totals = db.execute("SELECT kind,outcome,n FROM totals LIMIT 6") if include_totals else ()
                    for kind, outcome, total in totals:
                        if kind in counts and outcome in counts[kind] and type(total) is int and total >= 0:
                            counts[kind][outcome] = total
    except (OSError, ValueError, RuntimeError, sqlite3.Error, AttributeError, TypeError, KeyError) as exc:
        from .owner_state import _activation_interrupted

        reason, saved, messages = "updating" if _activation_interrupted(exc) else "cursor_unavailable", {}, {}
    fallback = reason if reason in DISCOVERY - {"ready"} or reason in {
        "disabled", "updating", "cursor_unavailable", "handoff_pending", "handed_off", "main_required"} else "not_started"
    return {"enabled_domains": names, "domains": _details(names, saved, fallback, messages),
            "cursor": cursor, "discovery": discovery, "reason": reason,
            "message": messages.get(reason, REASONS[reason]), "counts": counts}


def status_line(data):
    cursor = data["cursor"]
    counts = " ".join(f"{kind}={r['activated']}/{r['dormant']}/{r['failed']}"
                      for kind, r in data["counts"].items())
    details = render_domains(data).replace("\n", "；")
    return (f"存储切换 域={','.join(data['enabled_domains']) or '-'} "
            f"游标={cursor['visited']} 本地={int(cursor['main_checked'])} 完成={int(cursor['done'])} "
            f"盘点={data['discovery']} 已激活/休眠/失败 {counts} {data['reason']}：{data['message']}" + (f" {details}" if details else ""))


def _runtime_sidefiles(path, observe):
    # SQLite 可在正常读写间隙撤下辅助文件；只容许确知缺席或同属主的可信普通件。
    for suffix in ("-wal", "-shm", "-journal"):
        info = observe(path.with_name(path.name + suffix), require_owner=True)
        if info is not None and info.st_mode & 0o022:
            raise PermissionError("runtime_sidefile_unverified")


@contextmanager
def runtime_snapshot(path, *, blocking=True, readonly_shm=False):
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
        with readonly_sqlite_connection(path, blocking=blocking, require_private_directory=False,
                                        stable_wal_snapshot=True, readonly_shm=readonly_shm) as db:
            db.execute("BEGIN")
            yield db
        verify()
        if identity() != expected:
            raise ValueError("runtime_changed")


def _state_absent(path):
    """缺主件而有孤立旁件不作未迁移证明。"""
    from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES

    try:
        path.lstat()
    except FileNotFoundError:
        for suffix in (*SQLITE_SIDECAR_SUFFIXES, ".recovery-intent.json"):
            try:
                os.lstat(f"{path}{suffix}")
            except FileNotFoundError:
                continue
            raise ValueError("state_sidefile_unverified") from None
        return True
    return False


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
            raise ValueError("missing_runtime")
        with runtime_snapshot(runtime, blocking=False) as db:
            raised = storage_headers(db)[1]
            marks = dict(db.execute("SELECT key,value FROM metadata WHERE key IN (?,?,?)",
                                    (state._WITNESS, state._PREPARE, EXPORT_TOKEN_KEY)))
        verify()
        if not exists and not marks and not raised and _state_absent(path):
            verify()
            return False, ()
        if state._PREPARE in marks:
            raise state.OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
        if state._WITNESS in marks and not exists:
            raise state.OwnerStateError(state._MISSING)
        if set(marks) != {state._WITNESS} or not exists:
            raise ValueError("witness_unknown")
        with state._owner(root) as owner:
            ticket = state._read_ticket(owner)
            if not ticket or not ticket.published or ticket.epoch != marks[state._WITNESS]:
                raise ValueError("witness_unknown")
            owner.state_file(ticket)
            with readonly_sqlite_connection(path, blocking=False, require_private_directory=False,
                                            stable_wal_snapshot=True) as db:
                db.execute("BEGIN")
                if db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
                    raise ValueError("witness_unknown")
                rows = db.execute("SELECT domain,state,epoch FROM meta LIMIT 513").fetchall()
                if len(rows) > 512 or any(epoch != ticket.epoch for _, _, epoch in rows):
                    raise ValueError("inventory_gap")
                owner.state_file(ticket)
                owner.check()
                return True, tuple(name for name, phase, _ in rows if raised or phase != "exported")


def locked_route(root, domain):
    """原 JSON 锁内重读，不依赖域注册表或任何读缓存。"""
    from ..io.readonly_sqlite import ProjectionPermissionRepairRequired
    from . import owner_state as state

    try:
        return state.domain_moved_exact(root, domain)
    except ProjectionPermissionRepairRequired:
        # 旧户根可能合法只读开放，不能因未发布的状态库要求私有而误停旧写。
        # 只接受刚核实的同属主、不可组写、旧代且无任何准备/发表/交接见证、无状态库。
        exists, _ = _inventory_row(root)
        if exists:
            raise
        return False


_UNKNOWN = "STORAGE_ROUTE_INVENTORY_UNVERIFIED"
_DEBT = "STORAGE_UNREGISTERED_MOVED_DOMAIN"
_ROUTE_MESSAGES = {
    _UNKNOWN: "本户存储见证未核实，保留精确路由，待核对同户原库。",
    "STORAGE_ROUTE_SNAPSHOT_PENDING": "本户两库尚无稳定的一致快照，暂按域精确核实。",
    _DEBT: "本户仍有未注册的迁移域，保留精确路由，须由原授权版本完成导回。",
    "OWNER_STATE_IDENTITY_CHANGED": "本户身份与迁移见证不符，保留精确路由，须核对同户同代原库。",
    "OWNER_STATE_MISSING_WITH_WITNESS": "本户有迁移见证但缺少对应状态库，暂停迁移并核对同代备份。",
    "OWNER_STATE_NOT_CONFIRMED": "本户迁移尚未确认，保留精确路由，等待原授权流程复核。",
    "registered": "本户有启用的域，按域精确路由。",
}


def _route_stamp(root):
    """只复用两份静置投影；热 WAL 即使主文件没变，也可能已有新的准备记录。"""
    from ..io.verified_read_cache import _stamp_trustworthy, projection_file_stamp
    from ..runtime_db.schema import runtime_db_path

    def cold(path):
        stamp = projection_file_stamp(path)
        # 库族末项是代次锁，保留其身份；其余旁件（含恢复意图）均不允许命中。
        if (stamp and stamp[1] == os.fsencode(root) and not any(stamp[2][1:-1])
                and _stamp_trustworthy(stamp)):
            return stamp
        return None

    runtime = cold(runtime_db_path(root))
    if runtime is None:
        return None
    path = root / "owner_state.sqlite3"
    if _state_absent(path):
        return runtime, None
    main = cold(path)
    if main and main[0] == runtime[0]:
        return runtime, main
    return None


def _decision(root, *, inspect=False):
    """本次核实的未注册迁移域；None 表示本户全部精查。离线检查不读写进程缓存。"""
    import logging
    import time

    from ..io.verified_read_cache import VERIFIED_READ_REUSE_MAX_SECONDS
    from . import owner_state as state

    if not root.is_absolute() or ".." in root.parts:
        return None, _UNKNOWN
    slots = state._ROUTE_SLOTS
    if not inspect and len(slots) >= state._MOVED_CACHE_MAX_ENTRIES and root not in slots:
        try:
            slots.popitem()
        except KeyError:
            pass
    slot = {} if inspect else slots.setdefault(root, {})
    registry = ENABLED
    pid = os.getpid()
    started = time.monotonic()
    try:
        before = _route_stamp(root)
        cached = slot.get("row")
        if (before is not None and cached and cached[0] == pid and cached[1] is registry
                and cached[2] == before and 0 <= started - cached[3] < VERIFIED_READ_REUSE_MAX_SECONDS):
            if slots.get(root) is slot and registry is ENABLED:
                return cached[4]
            return None, _UNKNOWN
        slot.pop("row", None)
        exists, names = _inventory_row(root)
        moved = frozenset(names)
        registered = {d.name for entry in registry for d in entry.domains}
        result = moved, _DEBT if moved - registered else None
        if before is None and exists:
            # 单库当前读只够证明不存在状态库及其见证。两库在变时不能用任何漏列授权旧读。
            result = None, result[1] or "STORAGE_ROUTE_SNAPSHOT_PENDING"
        elif before is not None:
            if exists != (before[1] is not None) or _route_stamp(root) != before:
                raise ValueError("inventory_changed")
            if not inspect:
                slot["row"] = pid, registry, before, started, result
        if registry is not ENABLED or (not inspect and slots.get(root) is not slot):
            result = None, _UNKNOWN
    except state.OwnerStateError as exc:
        result = None, exc.code if exc.code in _ROUTE_MESSAGES else _UNKNOWN
    except (OSError, RuntimeError, ValueError, sqlite3.Error, TypeError):
        result = None, _UNKNOWN
    reason = result[1]
    if not inspect and reason != slot.get("warning"):
        slot["warning"] = reason
        if reason:
            logging.getLogger(__name__).warning("%s: %s", reason, _ROUTE_MESSAGES[reason])
    return result


def needs_route(root, domain):
    if any(domain.name == d.name for entry in ENABLED for d in entry.domains):
        return True
    names, _ = _decision(root)
    return names is None or domain.name in names


def count_inspected_route(counts, root):
    """只汇总本次 inspect 已选择的户；不推断其他进程当前缓存了几户。"""
    names, reason = _decision(root, inspect=True)
    counts["decisions"] += 1
    if names is None or names or ENABLED:
        counts["exact"] += 1
        code = reason or "registered"
        row = counts["reasons"].setdefault(code, {"count": 0, "message": _ROUTE_MESSAGES[code]})
        row["count"] += 1
