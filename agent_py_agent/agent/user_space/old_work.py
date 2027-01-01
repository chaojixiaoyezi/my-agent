"""任务文件夹（tasks）和运行记录（runs）很久没人用就收走，不然只增不减。

先挪进同级的 unused-trash；在那里又放满回收站的天数、这期间也没人动过，才真删。tasks 里的那份本人看得到，挪回原处就恢复，并重新计时。
有没有人在用只看证据：文件和目录的改动时间、文件的读取时间、有没有地方写着它的路径、有没有程序正开着它、它的任务了结了没有。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from datetime import date, timedelta
from itertools import islice
from pathlib import Path

from ..common.cleanup_calendar import DAY_SECONDS
from ..common.home_paths import UNUSED_TRASH, owner_run_storage_key
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath

logger = logging.getLogger(__name__)

# measured: 本机主账号 58 天攒了 5.3 万个运行记录，天天全部重看太费；还在用的隔 30 天再看一次。
LOOK_AGAIN_DAYS = 30
# measured: 看一项约 5 微秒，64 项不到 1 毫秒；一拍 75 毫秒的时限不会超出多少，又保证每拍都往前走。
ENTRIES_PER_CLOCK_COUNT = 64
# measured: 本机抽看 10 个任务文件夹共 10 万项，最深 26 层；超过 60 层的留着不动，免得递归过深。
TREE_DEPTH_LIMIT_COUNT = 60
# measured: 停下的位置存进维护状态，那里一份最多 16384 字节；给名单和别的字段留出一半，路径更长的文件夹留着不动。
POSITION_LIMIT_BYTES = 9000
# measured: 一行提示最多 500 字，8 个名字每个截到 40 字还放得下说明；其余只报总数。
NAMES_IN_NOTICE_COUNT = 8
# measured: 一千个名字 0.09 MB，0.8 毫秒读完；目录里有几十万个文件时也不一下子全读进来。
NAMES_PER_BATCH_COUNT = 1000
# measured: 本机 1144 个技能、脚本和工作流文件最大 35 KB；超过 2 MB 的是数据，不是写着任务路径的说明。
MENTION_FILE_MAX_BYTES = 2 * 1024 * 1024
# measured: 本机这 1144 个文件读一遍 55 毫秒。多过 5000 个就看不过来了，那时有内容的文件夹一律不动。
MENTION_FILES_LIMIT_COUNT = 5000
# measured: 本机的调度账本 1.2 MB，留出 20 多倍；再大就读不了，那时有内容的文件夹一律不动。
SCHEDULER_STORE_MAX_BYTES = 32 * 1024 * 1024

_TOPS = ("tasks", "runs")
# 底座自己给任务建文件夹用的名字，别的都是代理起的，可能写进了脚本。
_HOST_MADE = ("gwreq-", "stask-")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


class _InUse(Exception):
    """最近有人用过，或者不能动。"""


class _OutOfTime(Exception):
    """这一拍的时间用完，args[0] 是最后看完的那一项的位置。"""


@contextmanager
def _opened(owner: Path, parts: tuple[str, ...], *, create: bool = False):
    fd = open_directory_beneath(owner, parts, create=create, require_dir_fd=True)
    try:
        yield fd
    finally:
        os.close(fd)


def _sorted_names(directory: int) -> list[str]:
    return sorted(os.listdir(directory), key=os.fsencode)


# 函数用途: 文件名存进维护状态用的写法，大小顺序不变。旧压缩包解出来的乱码名字直接存会让整份状态写不进去。
def _code(name: str) -> str:
    return os.fsencode(name).hex()


def _rename(owner: Path, source: tuple[str, ...], target: tuple[str, ...], seen: os.stat_result) -> None:
    with _opened(owner, source[:-1]) as before, _opened(owner, target[:-1], create=True) as after:
        now = os.lstat(source[-1], dir_fd=before)
        # 看完以后同名的换成了别的，或者刚有人动过，就不挪。
        if (now.st_dev, now.st_ino, now.st_ctime_ns) != (seen.st_dev, seen.st_ino, seen.st_ctime_ns):
            raise _InUse
        os.rename(source[-1], target[-1], src_dir_fd=before, dst_dir_fd=after)


# 函数用途: 读过的文件会不会留下读取时间。Linux 默认会（至多一天记一次），挂成 noatime 的不会，macOS 也不会。
def _reads_leave_traces(directory: int) -> bool:
    return hasattr(os, "ST_NOATIME") and not os.fstatvfs(directory).f_flag & os.ST_NOATIME  # absent: macOS 没有这个标志，读取也不记时间。


class _Slice:
    """一拍里共用的东西：时限、计数，以及只在真要收的时候才读的引用。"""

    def __init__(self, request, days: int, trash_days: int) -> None:
        self.home = request.home
        self.owner = Path(request.home.owner_home_dir)
        self.budget = request.budget
        self.now, self.days, self.trash_days = request.now, days, trash_days
        self.looked = self.items = self.bytes = self.files = self.moved = self.dropped = self.emptied = self.freed = 0
        self.errors: list[dict[str, str]] = []
        self._busy = self._texts = self._programs = None

    def tick(self, position: tuple[str, ...]) -> None:
        self.looked += 1
        if self.looked % ENTRIES_PER_CLOCK_COUNT == 0 and self.budget.remaining_ms() <= 0:
            raise _OutOfTime(position)

    def failed(self, code: str, parts: tuple[str, ...]) -> None:
        if len(self.errors) < 8:
            self.errors.append({"code": code, "path": "/".join(parts)})

    def names(self, parts: tuple[str, ...]) -> list[str]:
        try:
            with _opened(self.owner, parts) as fd:
                return _sorted_names(fd)
        except FileNotFoundError:  # absent: 新账号还没有任务、没有技能，也没有回收站。
            return []
        except OSError as exc:  # keep: 读不了的地方（名字像日期的文件、链接、没权限）记错跳过，别的照看。
            self.failed(type(exc).__name__, parts)
            return []

    def _json(self, parts: tuple[str, ...]) -> dict:
        body = self._read(parts, MENTION_FILE_MAX_BYTES)
        value = json.loads(body) if body else {}
        if not isinstance(value, dict):
            raise ValueError("运行记录不是预期的格式")
        return value

    def _read(self, parts: tuple[str, ...], limit: int) -> bytes:
        try:
            body = read_bytes_beneath(self.owner, parts, max_bytes=limit, require_dir_fd=True) or b""
        except FileNotFoundError:  # absent: 没有这份记录，或者它所在的目录还没建过。
            return b""
        self.bytes += len(body)
        return body

    def open_task(self, parts: tuple[str, ...], *, without_record: bool) -> bool:
        """这份运行记录的任务还没了结：被打断、等人回答的，以后还能接着做。没有记录时返回 without_record。"""
        from .run_workspace_locks import (
            _FINISHED,
            _SCHEDULED_SOURCES,
            scheduler_busy_run_ids,
        )

        state = self._json((*parts, "work", "state.json"))
        if not state:
            return without_record
        status = str(state.get("status") or "").strip().upper()
        if status in _FINISHED:
            return False
        if status != "RUNNING":
            return True
        # 后台跑的任务结束后记录里仍写着 RUNNING：定时的以调度账为准，派出去的以任务登记为准。
        task_id = str(state.get("task_id"))
        if task_id.startswith("srun_"):
            if self._busy is None:
                self._busy = scheduler_busy_run_ids(self.owner)
            return task_id in self._busy
        source = self._json((*parts, "work", "run_workspace.json")).get("source")
        return source not in _SCHEDULED_SOURCES or self._link_open(task_id)

    def _link_open(self, task_id: str) -> bool:
        from ..conversation.models import THREAD_TASK_LINK_INACTIVE_STATUSES
        from ..conversation.store import ConversationStore
        from .storage_lanes import owner_conversation_roots

        for root in owner_conversation_roots(self.home):
            link, error = ConversationStore(root, initialize=False).tasks.load_report(task_id)
            if error is not None or link is not None and link.status not in THREAD_TASK_LINK_INACTIVE_STATUSES:
                return True
        return False

    def mentioned(self, day: str, name: str) -> bool:
        """定时任务、技能、固定脚本、工作流、说明和长期记忆里写着它的路径，或者有程序正开着它。"""
        if self._texts is None:
            self._texts = [self._read(("data", "scheduler", "store.json"), SCHEDULER_STORE_MAX_BYTES), *self._notes()]
            self._programs = list(_open_programs())
        path = f"{day}/{name}"
        wanted = (os.fsencode(path), json.dumps(path)[1:-1].encode())
        return any(key in text for text in (*self._texts, *self._programs) for key in wanted)

    def _notes(self):
        files = [("AGENTS.md",), ("USER.md",), ("SOUL.md",), ("memory.md",), ("memory-hot.md",), *self._memory_files()]
        for folder in (("skills",), ("scripts",), ("workflows",), ("workspace", ".agents", "skills")):
            files += self._files_below(folder)
        if len(files) > MENTION_FILES_LIMIT_COUNT:
            self.failed("TOO_MANY_NOTES", ("skills",))
            raise _InUse
        for parts in files:
            try:
                yield self._read(parts, MENTION_FILE_MAX_BYTES)
            except (OSError, ValueError):  # keep: 不是普通小文件（目录、链接、大附件）就不会是写路径的说明。
                continue

    def _memory_files(self):
        from ..memory_store.generation_manifest import MemoryGenerationStore

        folder = ("memory", "long_term")
        try:
            # 长期记忆分片存，总单里写着现在用哪几片；老账号还没分片，就是一个文件。
            listed = MemoryGenerationStore(self.owner.joinpath(*folder, "memory.jsonl")).manifest() or {}
        except (OSError, ValueError) as exc:  # keep: 总单坏了由记忆自己修，这里少看一处，文件夹还有 30 天可以挪回来。
            self.failed(type(exc).__name__, folder)
            listed = {}
        for segment in listed.get("segments", [{"path": "memory.jsonl"}]):
            yield (*folder, *Path(segment["path"]).parts)
        for name in self.names(("memory", "lessons")):
            yield ("memory", "lessons", name)

    def _files_below(self, folder: tuple[str, ...]) -> list[tuple[str, ...]]:
        """这里每一层的文件：技能可以分组放，也会带自己的说明和小脚本。点开头的目录是草稿、存档和 .git，不看。"""
        found = []
        try:
            with _opened(self.owner, folder) as top:
                for base, inner, leaves, _fd in os.fwalk(".", dir_fd=top):
                    inner[:] = [name for name in inner if not name.startswith(".")]
                    found += [(*folder, *base.split("/")[1:], leaf) for leaf in leaves]
                    if len(found) > MENTION_FILES_LIMIT_COUNT:
                        break
        except FileNotFoundError:  # absent: 还没有技能、脚本或工作流。
            return []
        except OSError as exc:  # keep: 读不了的地方（链接、没权限）记错跳过，别的照看。
            self.failed(type(exc).__name__, folder)
        return found


def _open_programs():
    """正在跑的程序的命令行和所在目录。只有 Linux 有 /proc，别的系统靠改动时间。"""
    if not os.path.isdir("/proc/self"):
        return
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            yield os.fsencode(os.readlink(f"/proc/{pid}/cwd"))
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                yield handle.read(65536)
        except OSError:  # keep: 程序刚退出，或者是别的系统账号的，看不到也就不会是这个人的任务。
            continue


def _check_tree(step: _Slice, parent: int, name: str, at: tuple[str, ...], *, limit: float, reads: bool, stop_at_files: bool,
                path: tuple[str, ...] = ()) -> None:
    """从上次停下的地方接着看这棵树。看到一个够新的时间，或者换了一块盘，就不用再看了。"""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        here = os.fstat(fd)
        if here.st_mtime >= limit or here.st_dev != os.fstat(parent).st_dev or len(path) > TREE_DEPTH_LIMIT_COUNT:
            raise _InUse
        names = _sorted_names(fd)
        if at:
            names = names[bisect_left(names, bytes.fromhex(at[0]), key=os.fsencode):]
        for child in names:
            inner = ()
            if at and _code(child) == at[0]:
                if len(at) == 1:
                    continue
                inner = at[1:]
            seen = os.lstat(child, dir_fd=fd)
            if stat.S_ISDIR(seen.st_mode):
                _check_tree(step, fd, child, inner, limit=limit, reads=reads, stop_at_files=stop_at_files, path=(*path, child))
            else:
                step.files += 1
                # work/state.json 是底座自己的记录，列任务时会读它，读过不算有人在用。
                read_by_host = path == ("work",) and child == "state.json"
                if stop_at_files or max(seen.st_mtime, seen.st_atime if reads and not read_by_host else 0) >= limit:
                    raise _InUse
            step.tick((*path, child))
    finally:
        os.close(fd)


def _remove_empty(parent: int, name: str) -> None:
    """只去掉目录。这时正好有人放进文件，就会停在那一层，文件不受影响。"""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        for child in os.listdir(fd):
            _remove_empty(fd, child)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)


def _look_at(step: _Slice, shelf: tuple[str, ...], name: str, cursor: dict) -> None:
    """看一个文件夹：空的去掉，没人用的挪走，其余不动。在回收站里的，挪进宿主自己的 trash 就是要删了。"""
    top, day, in_trash = shelf[0], shelf[-1], len(shelf) > 2
    limit = step.now - (step.trash_days if in_trash else step.days) * DAY_SECONDS
    with _opened(step.owner, shelf) as parent:
        info = os.lstat(name, dir_fd=parent)
        if not stat.S_ISDIR(info.st_mode) or max(info.st_mtime, info.st_ctime) >= limit:
            return
        if top == "runs" and not in_trash and step.open_task((*shelf, name), without_record=True):
            return
        resumed = cursor.pop("at", {})
        if resumed.get("name") != _code(name):
            resumed = {"path": [], "files": 0}
        step.files, reads = resumed["files"], top == "tasks"
        try:
            _check_tree(step, parent, name, tuple(resumed["path"]), limit=limit, reads=reads,
                        stop_at_files=reads and not _reads_leave_traces(parent))
        except _OutOfTime as stopped:
            position = {"name": _code(name), "path": [_code(part) for part in stopped.args[0]], "files": step.files}
            if len(json.dumps(position)) > POSITION_LIMIT_BYTES:
                raise _InUse from None
            cursor["at"] = position
            raise
        # 底座建的空壳没有人会写进脚本；代理起名的空文件夹可能是某个脚本的输出目录，也要先查有没有人提到。
        if (step.files or not name.startswith(_HOST_MADE)) and top == "tasks" and _still_wanted(step, shelf, name):
            return
        if not step.files:
            _remove_empty(parent, name)
            step.emptied += 1
            return
    if in_trash:
        _rename(step.owner, (*shelf, name), ("trash", UNUSED_TRASH, *shelf[:1], *shelf[2:], name), info)
        step.dropped += 1
        return
    today = date.fromtimestamp(step.now).isoformat()
    _rename(step.owner, (*shelf, name), (top, UNUSED_TRASH, today, day, name), info)
    step.moved += 1
    if top == "tasks":
        cursor["told"] = cursor.get("told", 0) + 1
        if not name.startswith(_HOST_MADE) and len(cursor.setdefault("names", [])) < NAMES_IN_NOTICE_COUNT:
            cursor["names"].append(name.encode("utf-8", "replace").decode()[:40])


def _still_wanted(step: _Slice, shelf: tuple[str, ...], name: str) -> bool:
    day = date.fromisoformat(shelf[-1])
    # 任务文件夹按世界时分日期，运行记录按本地时间分，同一个任务可能差一天。
    key = owner_run_storage_key(os.fsencode(name).decode("utf-8", "replace"))
    records = [(*shelf, name), *(("runs", (day + timedelta(days=shift)).isoformat(), key) for shift in (-1, 0, 1))]
    return any(step.open_task(record, without_record=False) for record in records) or step.mentioned(shelf[-1], name)


def _day(name: str) -> date | None:
    try:
        return date.fromisoformat(name) if _DAY.fullmatch(name) else None
    except ValueError:  # keep: 日历上没有的日期不是按天建的目录，不动它。
        return None


def _due(day: date, today: date, through: date | None, days: int) -> bool:
    """够天数的日期看一次，以后每 30 天再看一次。中间停过机的，按上次做完的那天补上。"""
    age = (today - day).days - days
    before = (through - day).days - days if through else -1
    return age >= 0 and (before < 0 or age // LOOK_AGAIN_DAYS > before // LOOK_AGAIN_DAYS)


def _shelves(step: _Slice, today: date, through: date | None):
    """按固定顺序给出要看的目录：先是回收站里放满天数的，再是够天数的任务和运行记录。"""
    for top in _TOPS:
        for moved in step.names((top, UNUSED_TRASH)) if step.trash_days > 0 else ():
            if (_day(moved) or today) <= today - timedelta(days=step.trash_days):
                yield from ((top, UNUSED_TRASH, moved, day) for day in step.names((top, UNUSED_TRASH, moved)) if _day(day))
    for top in _TOPS:
        yield from ((top, day) for day in step.names((top,)) if (made := _day(day)) and _due(made, today, through, step.days))


def _order(shelf: tuple[str, ...]) -> tuple:
    return (len(shelf) == 2, _TOPS.index(shelf[0]), shelf[1:])


def _look_through(step: _Slice, cursor: dict, through: date | None) -> bool:
    """从上次停下的文件夹接着看，全部看完返回 True。"""
    stopped = tuple(cursor.get("shelf", ()))
    for shelf in _shelves(step, date.fromisoformat(cursor["day"]), through):
        if stopped and _order(shelf) < _order(stopped):
            continue
        if shelf != tuple(cursor.get("shelf", ())):
            cursor.update(shelf=list(shelf), after="")
            cursor.pop("at", None)
        names = step.names(shelf)
        for name in names[bisect_right(names, bytes.fromhex(cursor["after"]), key=os.fsencode):]:
            try:
                _look_at(step, shelf, name, cursor)
            except _OutOfTime:  # keep: 这一拍的时间用完，停在哪已经记下，下一拍接着看。
                return False
            except _InUse:  # keep: 还有人用的或者不能动的，留在原处，接着看下一个。
                pass
            except (OSError, ValueError, sqlite3.Error) as exc:  # keep: 一个文件夹看不了或搬不动只留下它自己，记错后接着看下一个。
                step.failed(type(exc).__name__, shelf)
            cursor.pop("at", None)
            cursor["after"] = _code(name)
            step.items += 1
            if step.budget.exhausted(step.items, step.bytes):
                return False
        _drop_empty_shelf(step.owner, shelf)
    return True


def _drop_empty_shelf(owner: Path, shelf: tuple[str, ...]) -> None:
    for depth in range(len(shelf), 1, -1):
        try:
            with _opened(owner, shelf[:depth - 1]) as parent:
                os.rmdir(shelf[depth - 1], dir_fd=parent)
        except OSError:  # keep: 这一天还有留着的文件夹，正常。
            return


def _some_names(directory: int) -> list[str]:
    with os.scandir(directory) as entries:
        return [entry.name for entry in islice(entries, NAMES_PER_BATCH_COUNT)]


def _delete(step: _Slice, parent: int, name: str) -> None:
    """删到时间用完为止，下一拍从剩下的接着删。只读的目录先放开，跨到别的盘就停。这里是宿主自己的 trash，本人够不着。"""
    if os.lstat(name, dir_fd=parent).st_mode & 0o700 != 0o700:
        os.chmod(name, 0o700, dir_fd=parent)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if os.fstat(fd).st_dev != os.fstat(parent).st_dev:
            raise OSError("任务文件夹里挂着别的盘，不删")
        while children := _some_names(fd):
            for child in children:
                seen = os.lstat(child, dir_fd=fd)
                if stat.S_ISDIR(seen.st_mode):
                    _delete(step, fd, child)
                else:
                    os.unlink(child, dir_fd=fd)
                    step.freed += seen.st_blocks * 512 if seen.st_nlink == 1 else 0
                step.tick(())
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)


def _delete_retired(step: _Slice) -> bool:
    for name in step.names(("trash", UNUSED_TRASH)):
        try:
            with _opened(step.owner, ("trash", UNUSED_TRASH)) as parent:
                _delete(step, parent, name)
        except _OutOfTime:  # keep: 这一拍的时间用完，剩下的下一拍接着删。
            return False
        except OSError as exc:  # keep: 删不掉的（别的账号的文件、挂着的盘）留在 trash，明天再试，不挡后面的。
            step.failed(type(exc).__name__, ("trash", UNUSED_TRASH))
    return True


def _tell(step: _Slice, cursor: dict) -> bool:
    """在本人最近用的那个聊天里，下一次回复开头告诉他。没有聊天或写不进去返回 False，留到明天再说。"""
    from ..conversation.host_notices import host_notice, queue_host_notice
    from ..conversation.origin_notice_sync import note_in_window
    from ..conversation.store import ConversationStore
    from .storage_lanes import owner_conversation_roots

    def seen_in(row) -> list[str]:
        # 子代理、定时任务、后台委派的会话都带 thread_kind，本人看不到；internal 是底座自己用的。
        return [] if row.metadata.get("thread_kind") else [
            binding.channel for binding in row.channel_bindings if binding.channel not in ("", "internal", "local")]

    found = []
    for root in owner_conversation_roots(step.home):
        store = ConversationStore(root, initialize=False)
        found += [(row.updated_at, row, store) for row in store.threads.visible_report(
            limit=1, include=lambda row: bool(seen_in(row)))[0]]
    if not found:
        return False
    names = cursor.get("names", [])
    others = cursor["told"] - len(names)
    what = "、".join([*names, *([f"另外 {others} 个"] if names and others else [])])
    then, late = (f"，再过 {step.trash_days} 天还没人用就删除", "；只答应不挪，到期照样会删") if step.trash_days > 0 else ("", "")
    _, thread, store = max(found, key=lambda row: (row[0], row[1].thread_id))
    key = "old_work:" + cursor["day"]
    text = (f"{cursor['told']} 个任务文件夹很久没用过，已挪到 tasks/{UNUSED_TRASH}{then}"
            f"{'：' + what if what else ''}。要留哪个，让我把它挪回原处就行。")
    # 提示行只给本人看，聊天里的它看不见。不另记一句的话，本人说“留着”，它会满口答应却什么也没挪，到期照删。
    note_in_window(store, thread.thread_id, seen_in(thread)[0], text, key=key, tail=(
        f"\n（真把它从 tasks/{UNUSED_TRASH}/收走那天/原日期/ 挪回 tasks/原日期/ 才算留下{late}。）"))
    return queue_host_notice(store, thread.thread_id, host_notice("old_work", "OLD_WORK_MOVED", text, dedupe_key=key))


def _one_slice(step: _Slice, cursor: dict, today: date) -> bool:
    """接着上次的位置走一拍，今天的全部做完返回 True。"""
    through = _day(cursor.get("through", ""))
    # 时钟一度跑到将来，后来又调回来：那一天不算数，重新看一遍。
    through = through if through and through <= today else None
    if "day" not in cursor:
        if today in (through, _day(cursor.get("failed", ""))):
            return True
        cursor.pop("failed", None)
        cursor["day"] = today.isoformat()
    finished = _look_through(step, cursor, through) and _delete_retired(step)
    cursor.update(moved=cursor.get("moved", 0) + step.moved, dropped=cursor.get("dropped", 0) + step.dropped)
    if not finished:
        return False
    if cursor["moved"] or cursor["dropped"]:
        # 网关日志只记警告以上的。以后有人问文件夹去哪了，靠这一行查是哪天收的、哪天删的；分很多拍做，一天只写一行。
        logger.warning("OLD_WORK_MOVED owner=%s moved=%s deleted=%s", step.home.owner_id, cursor["moved"], cursor["dropped"])
    try:
        told = not cursor.get("told") or _tell(step, cursor)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:  # keep: 聊天库读不了时提示发不出去，清理照常收尾，明天再说。
        step.failed(type(exc).__name__, ("conversations",))
        told = False
    left = {} if told else {key: cursor[key] for key in ("told", "names") if key in cursor}
    day = cursor["day"]
    cursor.clear()
    cursor.update(through=day, **left)
    return True


def maintain_old_work_lane(request) -> dict:
    from ..memory_store.retention_scan import _load_policy

    idle = {"cursor": request.cursor, "complete": True, "items": 0, "bytes": 0}
    if os.name == "nt":
        return {**idle, "deferred_reason": "posix_only"}
    policy, error = _load_policy(request.home.owner_retention_json)
    if error is not None:
        return {**idle, "errors": [{"code": error.error_code}]}
    if request.legal_hold or policy.legal_hold or policy.legal_hold_task_ids:
        return {**idle, "deferred_reason": "legal_hold"}
    days = policy.unused_task_days
    if days <= 0:
        return {**idle, "deferred_reason": "kept_forever"}
    step, today, cursor = _Slice(request, days, policy.trash_days), date.fromtimestamp(request.now), dict(request.cursor)
    try:
        done = _one_slice(step, cursor, today)
    except (KeyError, TypeError, ValueError, OSError) as exc:  # keep: 停下的位置读不懂（别的版本写的），今天到此为止，明天从头看，不能天天卡在同一处。
        step.failed(type(exc).__name__, ("cursor",))
        through = request.cursor.get("through")
        cursor, done = {"through": through if isinstance(through, str) else "", "failed": today.isoformat()}, True
    return {"cursor": cursor, "complete": done, "items": step.items, "bytes": step.bytes,
            "deleted_items": step.emptied, "retired_task_trees": step.moved, "freed_bytes": step.freed,
            "backlog": int(not done), "errors": step.errors}
