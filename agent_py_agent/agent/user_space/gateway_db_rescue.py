"""网关主库坏了也要能自己起来：坏件整份留在旁边，平常的启动先建好新库，再把坏件里读得出来的记录放回去。

一个人的主库坏了由 runtime_db/salvage.py 抢救，只影响他自己；网关这一份是大家共用的，起不来就谁都用不了。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field, replace
from itertools import batched, groupby
from operator import itemgetter
from pathlib import Path

from ..common.json_io import _sync_parent_directory
from ..io.sqlite_connection import sqlite_error_details
from ..io.sqlite_probe import require_plain_sqlite_files
from ..io.sqlite_salvage import require_damage, rowid_batches
from . import kept_files

_LOGGER = logging.getLogger(__name__)
#: SQLite 用这两种主码说“文件坏了”和“这不是数据库”；忙、满、没权限、读盘出错都不算坏。
_DAMAGE_CODES = frozenset((sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB))
_SIDECARS = ("-wal", "-shm", "-journal")
#: 上次没走完停机，整份库就欠一次核对，旁边放前一个空文件；核对出坏页改成后一个名字，下次启动先抢救。
_CHECK_DUE, _DAMAGE_FOUND = ".check-due", ".damage-found"


@dataclass
class _RescueCounts:
    seen: int = 0
    back: int = 0
    derived: int = 0
    history_kept: int = 0
    history_renumbered: int = 0
    terminal_review: Counter[str] = field(default_factory=Counter)
    refused: Counter[str] = field(default_factory=Counter)
    read_errors: Counter[str] = field(default_factory=Counter)
    first_error: str = ""

    def unreadable(self, table, error):
        # 多次探到同一处、跳过的区间里夹着好页都可能发生。只数读错次数，不换算成丢失行数。
        self.read_errors[table] += 1
        if not self.first_error:
            self.first_error = str(error)

    def log(self, aside):
        reasons = ",".join(f"{key}={n}" for key, n in sorted(self.refused.items()) if n)
        places = ",".join(f"{table}={n}" for table, n in sorted(self.read_errors.items()))
        review = ",".join(f"{key}={n}" for key, n in sorted(self.terminal_review.items()))
        _LOGGER.error(
            "GATEWAY_DATABASE_RESCUED kept_as=%s records_back=%d records_seen=%d records_refused=%d "
            "history_kept=%d history_renumbered=%d terminal_review=%d review_by_reason=%s "
            "refused_by_reason=%s derived_skipped=%d read_errors=%d read_errors_by_table=%s "
            "unreadable_rows=%s first_error=%.180s 仅统计读到的记录，跳过的区间未核实",
            aside, self.back, self.seen, self.refused.total(), self.history_kept, self.history_renumbered,
            self.terminal_review.total(), review or "-", reasons or "-", self.derived,
            self.read_errors.total(), places or "-", "unknown" if self.read_errors else "none_detected",
            self.first_error or "-",
        )


def open_gateway_records(root: Path, *, clean_stop: bool | None = None) -> None:
    """单实例启动锁内接好共享记录。只有新库的导入已经落盘，坏件才从待接名字转为永久留存。"""
    root = Path(root)
    db = kept_files.db_path_for_root(root, "gateway")
    pending = db.with_name(db.name + ".damaged-pending")
    due, found = (db.with_name(db.name + mark) for mark in (_CHECK_DUE, _DAMAGE_FOUND))
    if _present(pending):
        require_plain_sqlite_files(pending)
        _LOGGER.warning("GATEWAY_DATABASE_RESCUE_RESUMED kept_as=%s", pending)
    elif _has_sidecar(pending):
        _set_aside(root, db, pending)
    else:
        try:
            # 等正式连接接手再关探针，否则异常退出留下的 WAL 会被 SQLite 从头重放两次。
            with ExitStack() as opening:
                if clean_stop is None:
                    clean_stop = _ended_by_itself(root)
                present, damaged = _present(db), _present(found)
                if present and not clean_stop:
                    due.touch()
                if not present or clean_stop and not damaged or _intact(db, full=damaged, opening=opening):
                    found.unlink(missing_ok=True)
                    kept_files.enable_gateway_on_startup(root)
                    return
        except sqlite3.DatabaseError as error:
            code = sqlite_error_details(error)["sqlite_primary_code"]
            if code not in _DAMAGE_CODES | {sqlite3.SQLITE_ERROR}:
                raise
            if not _present(db) or _intact(db, full=code in _DAMAGE_CODES):
                raise
        _set_aside(root, db, pending)

    kept_files.enable_gateway_on_startup(root)
    # 同目录保留着原件时文件号不会复用。归档只在提交后开始，搬到一半重启也能接上余下的文件。
    aside = db.with_name(f"{db.name}.damaged-{pending.stat().st_ino}")
    if not _has_sidecar(aside):
        from ..gateway_rescue_facts import restore_facts, settle_rescued_terminals

        counts = _RescueCounts()
        # 正文先入库，随后才能用本次恢复出的 processing 身份核对收尾记录。所有表一道耐久提交。
        with kept_files.transaction(root, durable=True) as target, closing(_readable_rows(pending, counts)) as rows:
            # 只记本事务开始时已结的目标行号。导入只插入、不覆盖，已有终答的决定不随坏件改变。
            target.execute("CREATE TEMP TABLE rescue_settled(id INTEGER PRIMARY KEY)")
            target.execute("INSERT INTO rescue_settled SELECT rowid FROM kept_files "
                           "WHERE family='gateway_request_terminal' AND pending=0")
            for table, group in groupby(rows, key=itemgetter(0)):
                records = (row for _, row in group)
                if table == "kept_files":
                    _put_back_kept(root, target, records, counts)
                else:
                    restore_facts(root, target, table, records, counts)
            settle_rescued_terminals(target, counts)
            target.execute("DROP TABLE temp.rescue_settled")
        counts.log(aside)
    _move_together(pending, aside)
    found.unlink(missing_ok=True)


def check_whole_database(root: Path, stop: threading.Event) -> None:
    """启动时只抽查，免得大家等着读完整份库；上次没走完停机的，开门以后在这里补一次完整核对。

    坏页只做记号：换库要在没有别人用的时候，由下次启动去做。
    """
    db = kept_files.db_path_for_root(Path(root), "gateway")
    due = db.with_name(db.name + _CHECK_DUE)
    if not _present(due):
        return
    try:
        intact = _intact(db, full=True, stop=stop)
    except sqlite3.OperationalError:  # keep: 停机打断了核对，欠着的记号还在，下次开门再补
        if not stop.is_set():
            raise
        return
    if intact:
        due.unlink()
        return
    os.replace(due, db.with_name(db.name + _DAMAGE_FOUND))
    _LOGGER.error("GATEWAY_DATABASE_PAGES_DAMAGED path=%s; 有些记录读不出来，重启一次网关就会自动修复", db)


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:  # absent: 不存在才算没有，权限和读盘错误不能让启动忘掉未完成的抢救
        return False
    return True


def _has_sidecar(db: Path) -> bool:
    return any(_present(Path(f"{db}{suffix}")) for suffix in _SIDECARS)


def _move_together(source: Path, destination: Path) -> None:
    # 主文件最后移动。中途停下时已经移走的旁件保留，未搬完的由下次启动接着搬。
    for suffix in (*_SIDECARS, ""):
        part = Path(f"{source}{suffix}")
        if suffix and not _present(part):
            continue
        target = Path(f"{destination}{suffix}")
        if _present(target):
            raise FileExistsError(f"抢救文件已存在，原件保留在 {part}，请核对 {target}")
        try:
            os.rename(part, target)
        except FileNotFoundError:  # absent: 最后一个读者退出时 SQLite 可撤走派生的共享内存，WAL 和主文件仍必须搬妥
            if suffix != "-shm" or _present(part):
                raise
            _LOGGER.info("GATEWAY_DATABASE_SHM_RELEASED path=%s", part)
    _sync_parent_directory(destination)


def _set_aside(root: Path, db: Path, pending: Path) -> None:
    kept_files.close_connections(root, scope="gateway")
    require_plain_sqlite_files(db)
    _move_together(db, pending)
    _LOGGER.error("GATEWAY_DATABASE_DAMAGED kept_as=%s; 另建新库，接回可读记录", pending)


# 函数用途: 上一个网关是不是自己走完停机的；看不出来就当作不是，多查一遍库。
def _ended_by_itself(root: Path) -> bool:
    try:
        state = json.loads((root / "gateway_state.json").read_bytes())
    except (OSError, ValueError):  # absent: 第一次启动没有这份状态；写了一半的状态正说明上次没走完停机
        return False
    return isinstance(state, dict) and state.get("status") == "stopped"


def _probe_gateway_pages(conn):
    """核对按键翻页的两端、行号中段及调度首项。两端行号分开定位，合写 min、max 会遍历全表。"""
    size = kept_files._LISTING_DEFAULT_PAGE_ROWS
    mismatch, queue, _ = conn.execute("""
        WITH first_keys AS (
            SELECT rowid AS id, family, key FROM kept_files INDEXED BY sqlite_autoindex_kept_files_1
            ORDER BY family, key LIMIT ?
        ), last_keys AS (
            SELECT rowid AS id, family, key FROM kept_files INDEXED BY sqlite_autoindex_kept_files_1
            ORDER BY family DESC, key DESC LIMIT ?
        ), ends AS (SELECT * FROM first_keys UNION ALL SELECT * FROM last_keys),
        middle AS (SELECT revision FROM kept_files NOT INDEXED
            WHERE rowid >= (SELECT min(rowid) FROM kept_files)/2 + (SELECT max(rowid) FROM kept_files)/2 - ?
            ORDER BY rowid LIMIT ?)
        SELECT EXISTS(SELECT 1 FROM ends LEFT JOIN kept_files AS original NOT INDEXED ON original.rowid=ends.id
                      WHERE original.family IS NOT ends.family OR original.key IS NOT ends.key),
               EXISTS(SELECT 1 FROM sqlite_master WHERE type='index' AND name='gateway_ready_queue_order'),
               (SELECT max(revision) FROM middle)
    """, (size, size, size // 2, size)).fetchone()
    if queue:
        conn.execute("""SELECT due FROM gateway_record_lookup INDEXED BY gateway_ready_queue_order
                        WHERE family='gateway_request_pending' AND history_wait=0 ORDER BY due LIMIT 1""").fetchone()
    return not mismatch


def _intact(db: Path, *, full: bool = False, opening: ExitStack | None = None,
            stop: threading.Event | None = None) -> bool:
    with ExitStack() as checking:
        conn = (opening or checking).enter_context(closing(sqlite3.connect(db, isolation_level=None)))
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)  # 只是来看：关上时不把 WAL 并进坏库
        if stop is not None:
            conn.set_progress_handler(stop.is_set, 1000)
        try:
            # 表内自洽仍可能有未建索引的列改了名。编译列引用即可发现，无需把正文读出来。
            conn("SELECT family, key, body, mtime_ns, revision, pending FROM kept_files")
            if full or not _probe_gateway_pages(conn):
                return conn.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
            return True
        except UnicodeDecodeError:  # keep: SQLite 的报错里都带着坏字节，这就是目录页坏了，交给抢救
            return False
        except sqlite3.DatabaseError as error:
            code = sqlite_error_details(error)["sqlite_primary_code"]
            if code in _DAMAGE_CODES:
                return False
            if code == sqlite3.SQLITE_ERROR:
                # 空库或尚未启用的旧库由原安装入口接手。已有表却编译不出规范列，才认作目录损坏。
                return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files'").fetchone() is None
            raise


def _state_families(pending):
    from .kept_file_families import families_for_scope

    def original_state(_body, _conn, _key):
        return pending

    # 正文和队列决定来自同一行。旁边的收尾标记不能按导入次序改变已隔离的状态或覆盖新库里的新版本。
    # 无待核列的旧表沿用正文检查，也不允许凭据在导入时改写已有终答。
    return {family.name: replace(family, is_pending=family.is_pending if pending is None else original_state,
                                 terminal_marker_settles_canonical=False)
            for family in families_for_scope("gateway")}


def _put_back_kept(root, target, records, counts):
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    families = {state: _state_families(state) for state in (None, 0, 1, 2)}
    for state, group in groupby(records, key=itemgetter(4)):
        bodies = (row[:4] for row in group)
        for batch in batched(bodies, RETENTION_SCAN_SLICE_ENTRIES):
            added = kept_files.put_back_rows(root, batch, families=families[state])
            counts.back += added
            if added < len(batch):
                # 只有部分接回的批次才回查目标主键，已有的新版本优先，缺键则是接管入口拒收了正文。
                missing = sum(target.execute("SELECT 1 FROM kept_files WHERE family=? AND key=?", row[:2]).fetchone() is None
                              for row in batch)
                counts.refused["kept_files.invalid_content"] += missing
                counts.refused["kept_files.key_present"] += len(batch) - added - missing


def _readable_rows(aside: Path, counts: _RescueCounts) -> Iterator[tuple[str, tuple]]:
    """先取业务正文，再取不能从正文重建的各表记录。"""
    from ..gateway_rescue_facts import fact_rows
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
    from .kept_file_families import FAMILIES

    try:
        with closing(sqlite3.connect(f"{aside.as_uri()}?mode=ro", uri=True, isolation_level=None)) as conn:
            conn.text_factory = bytes.decode
            conn.execute("PRAGMA writable_schema=ON")  # 文件比开头写的页数短时，仍可读剩下的页
            # 新库自己分配 revision，旧值即使解码失败也不影响正文和原待核决定。
            for batch, damage in rowid_batches(conn, "main", "kept_files", RETENTION_SCAN_SLICE_ENTRIES,
                                               positions=(0, 1, 2, 3, 5)):
                if damage:
                    counts.unreadable("kept_files", damage)
                for row in batch:
                    counts.seen += 1
                    if (len(row) < 5 or not isinstance(row[1], str) or not isinstance(row[2], str)
                            or not isinstance(row[3], bytes) or type(row[4]) is not int):
                        counts.refused["kept_files.invalid_type"] += 1
                        continue
                    family = FAMILIES.get(row[1])
                    if family is None or family.scope != "gateway":
                        counts.refused["kept_files.unknown_family"] += 1
                        continue
                    if not _valid_key(family, row[2]):
                        counts.refused["kept_files.invalid_key"] += 1
                        continue
                    if len(row) == 6 and (type(row[5]) is not int or row[5] not in (0, 1, 2)):
                        counts.refused["kept_files.invalid_pending"] += 1
                        continue
                    yield "kept_files", row[1:] if len(row) == 6 else (*row[1:], None)
            yield from fact_rows(conn, RETENTION_SCAN_SLICE_ENTRIES, counts)
    except (sqlite3.Error, UnicodeDecodeError) as error:
        require_damage(error)
        counts.unreadable("database", error)


def _valid_key(family, key):
    if "\x00" in key:
        return False
    try:
        *directory, name = family.materialize_relative_path(key)
    except ValueError:  # keep: 无法归属到登记路径的键留在坏件，计入 invalid_key
        return False
    return family.matches_name(name) and family.match_dir_parts(tuple(directory)) is not None
