"""检索库的行先排在本人的运行库里，攒够一组一起写进检索库；不管谁来查检索库，都先把排着的收进去。

检索库只是副本：会话正文和请求终态都在别处。一问一答的几行单独写，要动检索库二三十页；合成一组，每次只摊到几页。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import fields
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.packed_body import pack, unpack
from ..user_space import kept_files
from ..user_space.kept_file_families import extract_user_owner_root
from .records import LocalRecordInput, LocalRecordLogInput

if TYPE_CHECKING:
    from .store import LocalStore

_LOG = logging.getLogger(__name__)
# measured: 2026-12-24 一句话的检索行单独写是 88 次文件调用，排队写约 8 次；整组写一次，16 句 1,201 次，32 句 1,269 次（都算上冷开库），多一句只多 4 次。
_GROUP_WRITES_COUNT = 32
# measured: 一次提问排队的几行压着存约 1.5 KB；一页 64 次提问约 100 KB。
_PAGE_WRITES_COUNT = 64


# LLM: 只认本人主文件夹里的检索库；放在别处的库（测试、单独的工具）没有运行库可排队，照旧直接写。
# 函数用途: 这个检索库归哪个人，它在这个人的主文件夹里叫什么。
def _place(store: LocalStore) -> tuple[Path, str] | None:
    found = extract_user_owner_root(store.db_path.parts)
    return None if found is None else (found[0], "/".join(found[1]))


# LLM: 交代过的行在这个人的运行库里已经落库，进程中途被杀也不丢；排满一组顺手收一次，收不成的下次再收。
#   行里带着写它的时间，晚一点收进检索库，先后顺序不变。
# 函数用途: 把一次提问要写的检索行排进队；这个库不归某个人时返回假，由调用方直接写。
def hold(store: LocalStore, rows: list[LocalRecordInput | LocalRecordLogInput]) -> bool:
    place = _place(store) if kept_files.is_writable_process() else None
    if place is None:
        return False
    owner_root, name = place
    now = time.time()
    body = json.dumps([
        {**{field.name: getattr(row, field.name) for field in fields(row)},
         "written_at": now, "logged": isinstance(row, LocalRecordLogInput)}
        for row in rows
    ], ensure_ascii=False)
    with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
        held = conn.execute("INSERT INTO search_rows_waiting(store, body) VALUES (?, ?)",
                            (name, pack(body.encode("utf-8")))).lastrowid
    if held % _GROUP_WRITES_COUNT == 0:
        take(store)
    return True


def _asked(owner_root: Path, question: str, values: tuple[object, ...] = ()) -> list[tuple]:
    with kept_files.read_connection(owner_root, scope="user") as conn:
        return [tuple(row) for row in conn.execute(question, values)]


def _row(item: dict) -> LocalRecordInput | LocalRecordLogInput:
    return (LocalRecordLogInput if item.pop("logged") else LocalRecordInput)(**item)


# LLM: 先写进检索库再从队里去掉：中间被杀，下次把同一批再写一遍，记录按编号更新，结果一样。
#   直接写检索库的路径可能已经写过同一条更新的内容，排着的旧内容不能盖回去。
# 函数用途: 把这个检索库排着的行全部收进去。
def take(store: LocalStore) -> None:
    place = _place(store)
    if place is None or not kept_files.db_path_for_root(place[0], "user").exists():
        return  # 还没有运行库，就没有排着的；查一下不能替他建一个
    owner_root, name = place
    while waiting := _asked(owner_root, "SELECT seq, body FROM search_rows_waiting WHERE store=? ORDER BY seq LIMIT ?",
                            (name, _PAGE_WRITES_COUNT)):
        rows: list[LocalRecordInput | LocalRecordLogInput] = []
        for seq, body in waiting:
            try:
                rows += [_row(item) for item in json.loads(unpack(body))]
            except (ValueError, TypeError, KeyError, AttributeError) as exc:  # keep: 检索行只是副本，读不懂的一条不收，原文还在；别的照收
                _LOG.warning("SEARCH_ROWS_UNREADABLE store=%s seq=%s error=%s", store.db_path, seq, type(exc).__name__)
        stored = store.record_times([store.record_id_of(row) for row in rows])
        store.upsert_records([row for row in rows if row.written_at >= stored.get(store.record_id_of(row), 0.0)])
        with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
            conn.execute("DELETE FROM search_rows_waiting WHERE store=? AND seq<=?", (name, waiting[-1][0]))


# LLM: 旧版不认得排队的表，退回去之前必须收完；工作区已经删掉的，排着的行没有地方可去，跟着清掉。
# 函数用途: 把一个人排着的检索行都写进各自的检索库，返回写回的旧文件（没有）。
def export_waiting_rows(owner_home: Path) -> list[Path]:
    from .store import LocalStore

    for (name,) in _asked(owner_home, "SELECT DISTINCT store FROM search_rows_waiting"):
        if (path := owner_home / name).exists():
            take(LocalStore(path))
    return []
