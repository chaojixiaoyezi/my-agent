"""每日按本户目录的代次找遗留暂存。目录进度随原维护片走，不在请求上列历史。"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from ..common.cache_freshness import cache_stat_signature
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.heartbeat import process_start_time
from ..common.nofollow_fs import open_directory_beneath

_logger = logging.getLogger(__name__)
_STAGING_PREFIX = ".staging-"
_PROPOSALS = ("data", "skill_proposals")
_RUNS = ("data", "workflow_runs")
_REVIEW = "maintenance.staging:"


@dataclass(frozen=True)
class StagingAccess:
    """只有维护入口组装本片依赖，两个创建暂存目录的写者无需导入整套维护服务。"""

    store: ModuleType
    page: Callable
    holder_is_alive: Callable[[int, str], bool]
    proposal_writer_active: Callable[[Path], bool]


def staging_name() -> str:
    """保留十六进制临时名，在随机段后附持主。连同目录一次创建，正式发布不夹带文件。"""
    pid = os.getpid()
    birth = process_start_time(pid)
    if birth is None:
        _logger.warning("STAGING_START_UNAVAILABLE pid=%d 仅在进程退出后清理", pid)
    return _STAGING_PREFIX + uuid.uuid4().hex + f"{pid:08x}" + (birth or "").encode("ascii").hex()


def _stage_owner(parts):
    name = parts[-1]
    if not name.startswith(_STAGING_PREFIX):
        return None
    suffix = name[len(_STAGING_PREFIX):]
    legacy = r"[a-z0-9_]{8}" if parts[:-1] == _PROPOSALS else r"[0-9a-f]{32}"
    if re.fullmatch(legacy, suffix):
        return ()
    if not re.fullmatch(r"[0-9a-f]{32}[0-7][0-9a-f]{7}(?:[0-9a-f]{2})*", suffix):
        return None
    token = bytes.fromhex(suffix[40:]).decode("ascii", errors="replace")
    if token and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", token):
        return None
    return int(suffix[32:40], 16), token


def _level(parts):
    """库中只存位置。取出后重验层级，绝不接受正式 attempt 下面的同名目录。"""
    from ..workflows.models import safe_path_part

    if parts in (_RUNS, _PROPOSALS):
        return 0
    if parts[:2] == _RUNS and 4 <= len(parts) <= 6 and parts[3] == "artifacts":
        safe_path_part(parts[2])
        if len(parts) == 4:
            return 1
        safe_path_part(parts[4])
        if len(parts) == 5:
            return 2
    elif parts[:-1] != _PROPOSALS:
        raise ValueError("STAGING_LOCATION_INVALID")
    if _stage_owner(parts) is None:
        raise ValueError("STAGING_NAME_INVALID")
    return 3


def _key(parts):
    return _REVIEW + str(_level(parts)) + "/" + "/".join(parts)


@contextmanager
def _directory(root, parts):
    fd = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        yield fd
    finally:
        os.close(fd)


def _stamp(fd):
    return list(cache_stat_signature(os.fstat(fd)))


def _discover(access, root, parts, relative, saved, page, budget, found):
    from ..workflows.models import safe_path_part

    with _directory(root, parts) as fd:
        signature = _stamp(fd)
        if saved == json.dumps(signature):
            budget.charge(entries=1)
            return saved, None
        if page.get("signature") != signature:
            page = {}
        def consider(pinned, name):
            if relative == _PROPOSALS or len(relative) == 5:
                child = (*relative, name)
                if _stage_owner(child) is None:
                    return False
            else:
                try:
                    child = (*relative, safe_path_part(name))
                except ValueError:  # absent: 正式工作流编号不可能使用隐藏项或不合法的路径段
                    return False
                if relative == _RUNS:
                    child += ("artifacts",)
            if stat.S_ISDIR(os.stat(name, dir_fd=pinned, follow_symlinks=False).st_mode):
                found.add(_key(child))
            return False

        names, more, end = access.page(root, parts, page.get("position", {}),
                                       budget.max_entries - budget.entries,
                                       deadline=budget.deadline, visit=consider)
        budget.charge(entries=max(1, more.get("last_scanned", len(names))))
        if signature != _stamp(fd):
            return "", {}
        if end:
            return json.dumps(signature), None
        return "", {"signature": signature, "position": more}


def _retire(access, root, parts, relative, page, budget, cutoff, result):
    owner = _stage_owner(relative)
    if owner and access.holder_is_alive(*owner):
        return "", None
    with _directory(root, parts[:-1]) as parent, _directory(root, parts) as stage:
        if relative[:-1] == _PROPOSALS and access.proposal_writer_active(root.joinpath(*parts[:-1])):
            return "", None
        signature = _stamp(stage)
        if page.get("signature") != signature:
            page = {}
        if not page and os.fstat(stage).st_mtime >= cutoff:
            return "", None
        # 旧暂存里可能只有深层文件刚写过。先查完所有子项，再逐个删除，两遍都能交还时间片。
        frames = page.get("frames", [{}])
        if (not isinstance(frames, list) or not frames
                or any(not isinstance(frame, dict) or not isinstance(frame.get("position", {}), dict)
                       or (i and not isinstance(frame.get("name"), str)) for i, frame in enumerate(frames))
                or type(page.get("deleting", False)) is not bool):
            raise ValueError("STAGING_WALK_CURSOR_INVALID")
        deleting = page.get("deleting", False)
        while not budget.exhausted():
            below = tuple(frame["name"] for frame in frames[1:])
            folder = parts + below
            frame = frames[-1]
            with _directory(root, folder) as fd:
                if not os.path.samestat(os.fstat(stage), os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)):
                    return "", None
                names, position, end = access.page(root, folder, frame.get("position", {}), 1,
                                                    deadline=budget.deadline)
                budget.charge(entries=1)
                if not deleting:
                    frame["position"] = position
                if names:
                    name = names[0]
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if info.st_mtime >= cutoff and (not deleting or not stat.S_ISDIR(info.st_mode)):
                        return "", None
                    if stat.S_ISDIR(info.st_mode):
                        frames.append({"name": name})
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        if deleting:
                            os.unlink(name, dir_fd=fd)
                    else:
                        return "", None
                elif end:
                    if deleting:
                        if not below:
                            os.rmdir(parts[-1], dir_fd=parent)
                            result["retired"] += 1
                            return None, None
                        with _directory(root, folder[:-1]) as above:
                            os.rmdir(below[-1], dir_fd=above)
                    frames.pop()
                    if not frames:
                        if _stamp(stage) != signature:
                            return "", None
                        deleting, frames = True, [{}]
        current = _stamp(stage)
        if not deleting and current != signature:
            return "", None
        return "", {"signature": current, "frames": frames, "deleting": deleting}


def _review(access, root, base, key, saved, page, budget, cutoff, result, found):
    relative = tuple(key[len(_REVIEW):].split("/")[1:])
    if key != _key(relative):
        raise ValueError("STAGING_REVIEW_KEY_INVALID")
    parts = base + relative
    try:
        if _level(relative) == 3:
            return _retire(access, root, parts, relative, page, budget, cutoff, result)
        return _discover(access, root, parts, relative, saved, page, budget, found)
    except FileNotFoundError:
        # 运行可能尚无 artifacts。保留它的检查位置，建立首个步骤时最上层目录时间不会变。
        if _level(relative) == 1:
            try:
                with _directory(root, parts[:-1]):
                    return "", None
            except FileNotFoundError:  # absent: 运行目录本身已被收走，不再有待查步骤
                return None, None
        # 子项在枚举途中消失时，原目录也要再看，不能遗失它的检查位置。
        try:
            with _directory(root, parts):
                return "", None
        except FileNotFoundError:  # absent: 待查位置已经不存在，连同进度一起退役
            return None, None


def _record_failure(result, exc):
    from ..contracts.diagnostics import redact_diagnostic_text

    if "error_type" not in result:
        result.update(error_type=type(exc).__name__, error_message=redact_diagnostic_text(str(exc))[:300])


def _advance(access, home, cursor, now, budget, result):
    root, owner = Path(home.root), Path(home.owner_home_dir)
    base = owner.relative_to(root).parts
    if not isinstance(cursor, dict) or not isinstance(cursor.get("page", {}), dict):
        raise ValueError("STAGING_REVIEW_CURSOR_INVALID")
    after = cursor.get("after", _REVIEW)
    if not isinstance(after, str) or not after.startswith(_REVIEW):
        raise ValueError("STAGING_REVIEW_CURSOR_INVALID")
    limit = budget.max_entries - budget.entries
    rows = {}
    with _directory(root, base):
        database = access.store.db_path_for_root(owner, "user")
        if database.is_symlink():
            raise ValueError("STAGING_OWNER_DB_SYMLINK")
    if database.is_file(follow_symlinks=False):
        with access.store.read_connection(owner, scope="user") as conn:
            rows.update(conn.execute("SELECT key,value FROM metadata WHERE key>? AND key<? ORDER BY key LIMIT ?",
                                     (after, _REVIEW + "4", limit)))
    more = len(rows) == limit
    for parts in (_RUNS, _PROPOSALS):
        if (key := _key(parts)) > after:
            rows.setdefault(key, None)
    found, updates, remove = set(), {}, []
    page = cursor.get("page", {})
    for key, saved in sorted(rows.items()):
        # 新发现的下级和本级签收同一事务。下级在键序中一定靠后，下片从本级末尾接着取。
        if budget.exhausted() or (found and key[len(_REVIEW)] != after[len(_REVIEW)]):
            more = True
            break
        before = budget.entries
        try:
            value, resume = _review(access, root, base, key, saved, page, budget, now - DAY_SECONDS, result, found)
        except (OSError, ValueError) as exc:
            _record_failure(result, exc)
            result["kept"] += 1
            value, resume = saved, None
        if budget.entries == before:
            budget.charge(entries=1)
        if saved != value:
            if value is None:
                remove.append((key,))
            else:
                updates[key] = value
        if resume is not None:
            page, more = resume, True
            break
        page, after = {}, key
    if found or updates or remove:
        with access.store.transaction(owner, scope="user", durable=False, wait_ms=0) as conn:
            conn.executemany("INSERT OR IGNORE INTO metadata(key,value) VALUES(?,'')", ((key,) for key in found))
            conn.executemany("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", updates.items())
            conn.executemany("DELETE FROM metadata WHERE key=?", remove)
    if more or found:
        result.update(pending=True, cursor={"after": after, "page": page})


def advance_staging_cleanup(access: StagingAccess, home, prior, now, budget):
    result = {"pending": False, "retired": 0, "kept": 0}
    try:
        _advance(access, home, prior.get("cursor", {}), now, budget, result)
    except (OSError, sqlite3.Error, ValueError) as exc:
        _record_failure(result, exc)
        result.update(pending=True, cursor={} if isinstance(exc, ValueError) else prior.get("cursor", {}),
                      kept=result["kept"] + 1)
    result["scanned"] = budget.entries
    return result
