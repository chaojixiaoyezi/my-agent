"""协调者每拍只准备和提交一页旧子代理库存，最后一页才声明库存就绪。"""

import json
import os
import stat

from ....common.json_io import locked_json_path
from ....io import bounded_directory
from ....io.bounded_directory import directory_generation
from ....io.sqlite_pool import nonblocking_sqlite_checkout
from ....user_space.directory_paging import directory_page as portable_directory_page
from .run_index import SubagentRunIndexUnavailable, _inventory_has_locator

_CURSOR = "capacity_inventory_cursor"


def _identity(index):
    directory = directory_generation(index.workspace)
    info = index.path.lstat()
    if directory is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SubagentRunIndexUnavailable("项目运行库存或索引已换代")
    return directory[:2], (info.st_dev, info.st_ino)


def _state(db):
    return dict(db.execute("SELECT key,value FROM meta WHERE key IN ('inventory_ready',?)", (_CURSOR,)))


def _directory_ids(directory, names):
    ids = []
    for name in names:
        if not name or name in {".", ".."} or os.path.basename(name) != name or "\x00" in name:
            raise SubagentRunIndexUnavailable("项目运行库存续点含非法目录项")
        entry = directory / name
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or (stat.S_ISDIR(mode) and _inventory_has_locator(entry)):
            ids.append((name,))
    return ids


def advance_capacity_inventory(index, commit, *, batch_size):
    """返回本拍是否耐久推进；队列忙或被其它维护者先行时由原维护车道下次再试。"""
    limit = min(256, max(1, int(batch_size)))
    identity = _identity(index)
    with index.committed() as db:
        db.execute("BEGIN")
        previous = _state(db)
        if previous.get("inventory_ready") == 1:
            return False
        if previous.get("inventory_ready") != 0:
            raise SubagentRunIndexUnavailable("项目运行库存缺少就绪状态")
        progress = json.loads(previous[_CURSOR]) if _CURSOR in previous else {"phase": "reset", "after": 0}
        phase = progress.get("phase") if isinstance(progress, dict) else None
        if ((phase == "reset" and (type(progress.get("after")) is not int or progress["after"] < 0)) or
                (phase == "runs" and not isinstance(progress.get("after"), str))):
            raise SubagentRunIndexUnavailable("项目运行库存的 SQL 续点损坏")
        rows = []
        if phase == "reset":
            rows = db.execute("SELECT seq FROM inventory WHERE seq>? ORDER BY seq LIMIT ?",
                              (progress["after"], limit)).fetchall()
            following = {"phase": "runs", "after": ""} if len(rows) < limit else {"phase": phase, "after": rows[-1][0]}
        elif phase == "runs":
            rows = db.execute("SELECT run_id FROM runs WHERE run_id>? ORDER BY run_id LIMIT ?",
                              (progress["after"], limit)).fetchall()
            following = {"phase": "directory"} if len(rows) < limit else {"phase": phase, "after": rows[-1][0]}
        elif phase != "directory":
            raise SubagentRunIndexUnavailable("项目运行库存续点损坏")

    generation = None
    if phase == "directory":
        generation = directory_generation(index.workspace)
        if generation is None:
            return False
        cursor = progress.get("cursor") if list(generation) == progress.get("generation") else None
        if bounded_directory.native_directory_cursor_supported():
            names, cursor, exhausted = bounded_directory.directory_page(index.workspace, cursor or "", limit=limit)
        else:
            names, cursor, exhausted = portable_directory_page(index.workspace, (), cursor or {}, limit, require_dir_fd=False)
        rows = _directory_ids(index.workspace, names)
        following = None if exhausted else {"phase": phase, "generation": generation, "cursor": cursor}

    def publish():
        with nonblocking_sqlite_checkout(), locked_json_path(index.workspace / ".run-index-maintenance.guard", blocking=False):
            if _identity(index) != identity or (generation and directory_generation(index.workspace) != generation):
                return False
            with index.connect(write=True) as db:
                if _state(db) != previous:
                    return False
                if phase == "reset":
                    db.executemany("UPDATE inventory SET done=0,error_type='' WHERE seq=?", rows)
                else:
                    db.executemany("INSERT OR IGNORE INTO inventory(run_id) VALUES (?)", rows)
                if following is None:
                    db.execute("UPDATE meta SET value=1 WHERE key='inventory_ready'")
                    db.execute("DELETE FROM meta WHERE key=?", (_CURSOR,))
                else:
                    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                               (_CURSOR, json.dumps(following, separators=(",", ":"))))
                return True

    return commit(publish)
