"""模型调用的轮次明细先排在本人的运行库里，攒够一组一起写进冷段；谁来看任务明细，都先把排着的收进去。

一次问答一两轮。单独写要加锁、逐级开目录、写段文件、刷盘，再改六页索引；明细只供事后查看，晚一点成段不影响任何判断。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from functools import partial
from pathlib import Path

from ..common.packed_body import pack, unpack
from ..user_space import kept_files
from .task_call_retention import _pack_db, _runtime_owner_root
from .telemetry_ledger import _lock

_LOG = logging.getLogger(__name__)
# measured: 2026-12-24 一轮明细单独写进冷段是 38 次文件调用，排队写约 6 次；整组写一次，16 轮 600 次，32 轮 755 次（都算上冷开库），多一轮只多 10 次。
_GROUP_ROUNDS_COUNT = 32


# 函数用途: 这个主文件夹有没有运行库可以排队；没有的（测试、单独的目录、只看不写的进程）给 None。
def _place(home: Path) -> Path | None:
    owner_root = _runtime_owner_root(home) if kept_files.is_writable_process() else None
    return owner_root if owner_root is not None and kept_files.is_enabled(owner_root, scope="user") else None


# LLM: 排进去的已经在这个人的运行库里落库，进程中途被杀也不丢；排满一组顺手收一次，收不成的下次再收。
# 函数用途: 把一轮明细排进队；没有地方排队时返回假，由调用方直接写。
def hold(home: Path, task_id: str, round_data: dict, options: dict) -> bool:
    owner_root = _place(home)
    if owner_root is None:
        return False
    body = round_body(round_data, options)
    with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
        hold_in_tx(conn, owner_root, task_id, body)
    return True


def round_body(round_data: dict, options: dict) -> bytes:
    return pack(json.dumps({"options": options, "round": round_data}, ensure_ascii=False).encode("utf-8"))


def hold_in_tx(conn, owner_root: Path, task_id: str, body: bytes) -> None:
    held = conn.execute("INSERT INTO telemetry_rounds_waiting(task_id, body) VALUES (?, ?)",
                        (task_id, body)).lastrowid
    if held % _GROUP_ROUNDS_COUNT == 0:
        # 收整组要等段文件锁，只能在归还本人的写连接以后做。
        kept_files.after_commit(owner_root, partial(take, owner_root), scope="user")


def hold_with_record(conn, owner_root: Path, task_id: str, body: bytes) -> None:
    from ..runtime_db.schema import joined_runtime_transaction

    path = kept_files.db_path_for_root(owner_root, "user")
    try:
        with joined_runtime_transaction(conn, path) as part:
            hold_in_tx(part, owner_root, task_id, body)
            part.commit()
    except sqlite3.Error as exc:  # keep: 整笔还在时只撤可选明细，保留原调用记录。
        if not conn.in_transaction:
            raise
        _LOG.warning("TASK_ROUND_NOT_QUEUED task=%s 已撤回明细，请检查运行库 %s：%s", task_id, path, exc)


# 函数用途: 读出排着的明细，按任务和写法归拢，先后顺序不变；读不懂的一条丢掉并留日志。
def _by_task(waiting: list[tuple]) -> dict[tuple[str, str], list[dict]]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for seq, task_id, body in waiting:
        try:
            item = json.loads(unpack(body))
            grouped.setdefault((task_id, json.dumps(item["options"], sort_keys=True)), []).append(item["round"])
        except (ValueError, TypeError, KeyError, RecursionError) as exc:  # keep: 只少读不懂的这一条，别的照写
            _LOG.warning("TASK_ROUND_UNREADABLE task=%s seq=%s error=%s", task_id, seq, type(exc).__name__)
    return grouped


# LLM: 段文件先刷盘，再和索引、出队一起提交：中间被杀，段尾没登记的字节下次写时会被切掉，这一批原样再写一遍。
#   一个任务写不进去（明细已经按期清掉、水位对不上）只丢它的几轮并留日志，和单独写时一样；磁盘或库出错则整批留在队里。
# 函数用途: 把这个人排着的轮次明细全部写进冷段。
def take(home: Path) -> None:
    from .task_call_inspector import TaskCallInspector

    owner_root = _place(home)
    if owner_root is None:
        return
    with kept_files.read_connection(owner_root, scope="user") as conn:
        if conn.execute("SELECT 1 FROM telemetry_rounds_waiting LIMIT 1").fetchone() is None:
            return
    with _lock(home), _pack_db(home, write=True) as pack_db:
        conn = pack_db.connection
        waiting = [tuple(row) for row in conn.execute(
            "SELECT seq, task_id, body FROM telemetry_rounds_waiting ORDER BY seq")]
        for (task_id, options), rounds in _by_task(waiting).items():
            # 任务头没写成时，轮次水位也要退回，别让下次追加误判断档。
            conn.execute("SAVEPOINT waiting_task")
            try:
                TaskCallInspector(home, **json.loads(options)).add_held_rounds(task_id, rounds, pack_db)
            except (ValueError, TypeError, KeyError, RecursionError) as exc:  # keep: 只少这个任务的几轮，别的任务照写
                conn.execute("ROLLBACK TO waiting_task")
                _LOG.warning("TASK_ROUNDS_NOT_KEPT task=%s rounds=%s error=%s", task_id, len(rounds), type(exc).__name__)
            conn.execute("RELEASE waiting_task")
        if waiting:
            conn.execute("DELETE FROM telemetry_rounds_waiting WHERE seq<=?", (waiting[-1][0],))


# LLM: 给查看的人用：写不进去时已经成段的明细照样能看，排着的还在，下次再收。
# 函数用途: 看任务明细之前，把排着的收进来。
def take_before_reading(home: Path) -> None:
    try:
        take(home)
    except (OSError, ValueError, sqlite3.Error) as exc:  # keep: 磁盘满、库正忙或正在做回退准备，只少最近十几轮，别的照看
        _LOG.warning("TASK_ROUNDS_STILL_WAITING error=%s", type(exc).__name__)


# LLM: 只看不写的命令收不了队。它先读成段的、再来看这里：收队时出队和登记成段是同一笔提交，所以还排着的一定不在刚读到的里面，不会数两遍。
# 函数用途: 给只看不写的命令看这个任务还排着的几轮，按先后。
def still_waiting(home: Path, task_id: str) -> list[dict]:
    owner_root = None if kept_files.is_writable_process() else _runtime_owner_root(home)
    if owner_root is None or not kept_files.is_enabled(owner_root, scope="user"):
        return []

    def question(conn):
        known = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_rounds_waiting'").fetchone()
        return [] if known is None else [tuple(row) for row in conn.execute(
            "SELECT seq, task_id, body FROM telemetry_rounds_waiting WHERE task_id=? ORDER BY seq", (task_id,))]

    return [data for rounds in _by_task(kept_files.peek(owner_root, question)).values() for data in rounds]


# LLM: 退回命令独占着数据，却没有声明自己会写：一声明，它碰到的旧文件又会被收进库里。只有收队这一步要和网关做得一样——
#   旧的明细索引可能还没接进库，得先接进来，再把排着的并进去；下一行写回时会整个换掉旧索引，不先接就只剩这几轮。
# 函数用途: 退回旧版之前把排着的明细全部写进冷段，旧版不认得排队的表；没有另外的旧文件要写。
def export_waiting_rounds(owner_home: Path) -> list[Path]:
    with kept_files.writable_process_scope():
        take(owner_home)
    return []
