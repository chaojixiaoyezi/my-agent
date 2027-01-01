"""任务文件夹（tasks）和运行记录（runs）很久没人用就收走，不然只增不减。

先挪进同级的 unused-trash，放满回收站的天数再删。tasks 里的那份本人看得到，挪回原处就恢复，并重新计时。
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

from ..common.home_paths import (
    UNUSED_TASK_DAYS,
    UNUSED_TRASH,
    owner_run_storage_key,
)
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
# measured: 本机 906 个技能和脚本文件最大 31 KB；超过 2 MB 的是数据，不是写着任务路径的说明。
MENTION_FILE_MAX_BYTES = 2 * 1024 * 1024
# measured: 本机的调度账本 1.2 MB，留出 20 多倍；再大就读不了，那时有内容的文件夹一律不动。
SCHEDULER_STORE_MAX_BYTES = 32 * 1024 * 1024

_TOPS = ("tasks", "runs")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_SECONDS_PER_DAY = 86400  # measured: 一天的秒数，只用来把天数换成时间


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


def _names(owner: Path, parts: tuple[str, ...]) -> list[str]:
    try:
        with _opened(owner, parts) as fd:
            return _sorted_names(fd)
    except FileNotFoundError:  # absent: 新账号还没有任务、没有技能，也没有回收站。
        return []


# 函数用途: 文件名存进维护状态用的写法，大小顺序不变。旧压缩包解出来的乱码名字直接存会让整份状态写不进去。
def _code(name: str) -> str:
    return os.fsencode(name).hex()


def _rename(owner: Path, source: tuple[str, ...], target: tuple[str, ...]) -> None:
    with _opened(owner, source[:-1]) as before, _opened(owner, target[:-1], create=True) as after:
        os.rename(source[-1], target[-1], src_dir_fd=before, dst_dir_fd=after)


# 函数用途: 读过的文件会不会留下读取时间。Linux 默认会（至多一天记一次），挂成 noatime 的不会，macOS 也不会。
def _reads_leave_traces(directory: int) -> bool:
    return hasattr(os, "ST_NOATIME") and not os.fstatvfs(directory).f_flag & os.ST_NOATIME  # absent: macOS 没有这个标志，读取也不记时间。


class _Slice:
    """一拍里共用的东西：时限、计数，以及只在真要收的时候才读的引用。"""

    def __init__(self, request, days: int) -> None:
        self.owner = Path(request.home.owner_home_dir)
        self.budget = request.budget
        self.limit = request.now - days * _SECONDS_PER_DAY
        self.looked = self.items = self.bytes = self.files = self.moved = self.emptied = self.freed = 0
        self.errors: list[dict[str, str]] = []
        self._busy = self._texts = self._programs = None

    def tick(self, position: tuple[str, ...]) -> None:
        self.looked += 1
        if self.looked % ENTRIES_PER_CLOCK_COUNT == 0 and self.budget.remaining_ms() <= 0:
            raise _OutOfTime(position)

    def failed(self, code: str, parts: tuple[str, ...]) -> None:
        if len(self.errors) < 8:
            self.errors.append({"code": code, "path": "/".join(parts)})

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

        body = self._read((*parts, "work", "state.json"), MENTION_FILE_MAX_BYTES)
        if not body:
            return without_record
        state = json.loads(body)
        status = str(state.get("status") or "").strip().upper()
        if status in _FINISHED:
            return False
        # 定时任务的记录跑完后仍写着 RUNNING，调度账里没有这一轮就是结束了。
        identity = json.loads(self._read((*parts, "work", "run_workspace.json"), MENTION_FILE_MAX_BYTES) or b"{}")
        if status != "RUNNING" or identity.get("source") not in _SCHEDULED_SOURCES:
            return True
        if self._busy is None:
            self._busy = scheduler_busy_run_ids(self.owner)
        return state.get("task_id") in self._busy

    def mentioned(self, day: str, name: str) -> bool:
        """定时任务、技能、固定脚本、说明和长期记忆里写着它的路径，或者有程序正开着它。"""
        if self._texts is None:
            self._texts = [self._read(("data", "scheduler", "store.json"), SCHEDULER_STORE_MAX_BYTES), *self._notes()]
            self._programs = list(_open_programs())
        path = f"{day}/{name}"
        wanted = (os.fsencode(path), json.dumps(path)[1:-1].encode())
        return any(key in text for text in (*self._texts, *self._programs) for key in wanted)

    def _notes(self):
        files = [("AGENTS.md",), ("USER.md",), ("SOUL.md",), ("memory.md",), ("memory-hot.md",), ("memory", "long_term", "memory.jsonl")]
        for folder in (("skills",), ("scripts",), ("workspace", ".agents", "skills")):
            files += [(*folder, item, leaf) for item in _names(self.owner, folder) if not item.startswith(".")
                      for leaf in self._leaves((*folder, item))]
        for parts in files:
            try:
                yield self._read(parts, MENTION_FILE_MAX_BYTES)
            except (OSError, ValueError):  # keep: 不是普通小文件（目录、链接、大附件）就不会是写路径的说明。
                continue

    def _leaves(self, parts: tuple[str, ...]) -> list[str]:
        try:
            return _names(self.owner, parts)
        except OSError:  # keep: 技能和脚本目录里夹着的普通文件或链接，没有下一层可看。
            return []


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


def _check_tree(step: _Slice, parent: int, name: str, at: tuple[str, ...], *, reads: bool, stop_at_files: bool,
                path: tuple[str, ...] = ()) -> None:
    """从上次停下的地方接着看这棵树。看到一个够新的时间，或者换了一块盘，就不用再看了。"""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        here = os.fstat(fd)
        if here.st_mtime >= step.limit or here.st_dev != os.fstat(parent).st_dev or len(path) > TREE_DEPTH_LIMIT_COUNT:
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
                _check_tree(step, fd, child, inner, reads=reads, stop_at_files=stop_at_files, path=(*path, child))
            else:
                step.files += 1
                # work/state.json 是底座自己的记录，列任务时会读它，读过不算有人在用。
                read_by_host = path == ("work",) and child == "state.json"
                if stop_at_files or max(seen.st_mtime, seen.st_atime if reads and not read_by_host else 0) >= step.limit:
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


def _look_at(step: _Slice, top: str, day: str, name: str, cursor: dict) -> None:
    """看一个文件夹：空的去掉，没人用的挪走，其余不动。"""
    with _opened(step.owner, (top, day)) as parent:
        info = os.lstat(name, dir_fd=parent)
        if not stat.S_ISDIR(info.st_mode) or max(info.st_mtime, info.st_ctime) >= step.limit:
            return
        if top == "runs" and step.open_task((top, day, name), without_record=True):
            return
        resumed = cursor.pop("at", {})
        if resumed.get("name") != _code(name):
            resumed = {"path": [], "files": 0}
        step.files, reads = resumed["files"], top == "tasks"
        try:
            _check_tree(step, parent, name, tuple(resumed["path"]), reads=reads,
                        stop_at_files=reads and not _reads_leave_traces(parent))
        except _OutOfTime as stopped:
            position = {"name": _code(name), "path": [_code(part) for part in stopped.args[0]], "files": step.files}
            if len(json.dumps(position)) > POSITION_LIMIT_BYTES:
                raise _InUse from None
            cursor["at"] = position
            raise
        if not step.files:
            _remove_empty(parent, name)
            step.emptied += 1
            return
    if top == "tasks":
        records = ((top, day, name), ("runs", day, owner_run_storage_key(name)))
        if any(step.open_task(record, without_record=False) for record in records) or step.mentioned(day, name):
            return
    _rename(step.owner, (top, day, name), (top, UNUSED_TRASH, cursor["day"], day, name))
    step.moved += 1
    if top == "tasks":
        cursor["told"] = cursor.get("told", 0) + 1
        if not name.startswith(("gwreq-", "stask-")) and len(cursor.setdefault("names", [])) < NAMES_IN_NOTICE_COUNT:
            cursor["names"].append(name.encode("utf-8", "replace").decode()[:40])


def _due(day: str, cursor: dict, days: int) -> bool:
    """够天数的日期看一次，以后每 30 天再看一次。中间停过机的，按上次做完的那天补上。"""
    try:
        made = date.fromisoformat(day) if _DAY.fullmatch(day) else None
    except ValueError:  # keep: 日历上没有的日期不是按天建的任务目录，不动它。
        made = None
    if made is None:
        return False
    age = (date.fromisoformat(cursor["day"]) - made).days - days
    before = (date.fromisoformat(cursor["through"]) - made).days - days if cursor["through"] else -1
    return age >= 0 and (before < 0 or age // LOOK_AGAIN_DAYS > before // LOOK_AGAIN_DAYS)


def _look_through(step: _Slice, cursor: dict, days: int) -> bool:
    """从上次停下的文件夹接着看，全部看完返回 True。"""
    for top in _TOPS[_TOPS.index(cursor.get("top", _TOPS[0])):]:
        for day in _names(step.owner, (top,)):
            here = cursor.get("top") == top and cursor.get("date") == day
            if not _due(day, cursor, days) or (cursor.get("top") == top and day < cursor["date"]):
                continue
            if not here:
                cursor.update(top=top, date=day, after="")
                cursor.pop("at", None)
            names = _names(step.owner, (top, day))
            for name in names[bisect_right(names, bytes.fromhex(cursor["after"]), key=os.fsencode):]:
                try:
                    _look_at(step, top, day, name, cursor)
                except _OutOfTime:  # keep: 这一拍的时间用完，停在哪已经记下，下一拍接着看。
                    return False
                except _InUse:  # keep: 还有人用的或者不能动的，留在原处，接着看下一个。
                    pass
                except (OSError, ValueError) as exc:  # keep: 一个文件夹看不了或搬不动只留下它自己，记错后接着看下一个。
                    step.failed(type(exc).__name__, (top, day))
                cursor.pop("at", None)
                cursor["after"] = _code(name)
                step.items += 1
                if step.budget.exhausted(step.items, step.bytes):
                    return False
            try:
                with _opened(step.owner, (top,)) as root:
                    os.rmdir(day, dir_fd=root)
            except OSError:  # keep: 这一天还有留着的文件夹，正常。
                continue
    return True


def _some_names(directory: int) -> list[str]:
    with os.scandir(directory) as entries:
        return [entry.name for entry in islice(entries, NAMES_PER_BATCH_COUNT)]


def _delete(step: _Slice, parent: int, name: str) -> None:
    """删到时间用完为止，下一拍从剩下的接着删。只读目录先放开，跨到别的盘就停。"""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        here = os.fstat(fd)
        if here.st_dev != os.fstat(parent).st_dev:
            raise OSError("任务文件夹里挂着别的盘，不删")
        if here.st_mode & 0o300 != 0o300:
            os.fchmod(fd, 0o700)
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


def _empty_trash(step: _Slice, today: date, trash_days: int) -> bool:
    """放满天数的整天挪进宿主自己的 trash 再删，本人够不着，删到一半不会被搬回去用。"""
    if trash_days <= 0:
        return True
    last = (today - timedelta(days=trash_days)).isoformat()
    for top in _TOPS:
        for day in _names(step.owner, (top, UNUSED_TRASH)):
            if _DAY.fullmatch(day) and day <= last:
                try:
                    _rename(step.owner, (top, UNUSED_TRASH, day), ("trash", UNUSED_TRASH, f"{top}-{day}"))
                except OSError as exc:  # keep: 同名的一天还没删完，删完那份以后再挪。
                    step.failed(type(exc).__name__, (top, UNUSED_TRASH, day))
    for name in _names(step.owner, ("trash", UNUSED_TRASH)):
        try:
            with _opened(step.owner, ("trash", UNUSED_TRASH)) as parent:
                _delete(step, parent, name)
        except _OutOfTime:  # keep: 这一拍的时间用完，剩下的下一拍接着删。
            return False
        except OSError as exc:  # keep: 删不掉的（别的账号的文件、挂着的盘）留在 trash，明天再试，不挡后面的。
            step.failed(type(exc).__name__, ("trash", UNUSED_TRASH))
    return True


def _tell(home, cursor: dict, trash_days: int) -> None:
    """在本人最近用的那个聊天里，下一次回复开头告诉他。"""
    from ..conversation.host_notices import host_notice, queue_host_notice
    from ..conversation.store import ConversationStore
    from .storage_lanes import owner_conversation_roots

    def chat(row) -> bool:
        # 子代理、定时任务、后台委派的会话都带 thread_kind，本人看不到；internal 是底座自己用的。
        return not row.metadata.get("thread_kind") and any(
            binding.channel not in ("", "internal", "local") for binding in row.channel_bindings)

    found = []
    for root in owner_conversation_roots(home):
        store = ConversationStore(root, initialize=False)
        found += [(row.updated_at, row.thread_id, store) for row in store.threads.visible_report(limit=1, include=chat)[0]]
    if not found:
        return
    names = cursor.get("names", [])
    others = cursor["told"] - len(names)
    what = "、".join([*names, *([f"另外 {others} 个"] if names and others else [])])
    until = f"，{(date.fromisoformat(cursor['day']) + timedelta(days=trash_days)).strftime('%m-%d')} 删除" if trash_days > 0 else ""
    _, thread_id, store = max(found, key=lambda row: row[:2])
    queue_host_notice(store, thread_id, host_notice(
        "old_work", "OLD_WORK_MOVED",
        f"{cursor['told']} 个任务文件夹很久没用过，已挪到 tasks/{UNUSED_TRASH}/{cursor['day']}{until}"
        f"{'：' + what if what else ''}。要留哪个，让我把它挪回原处就行。", dedupe_key="old_work:" + cursor["day"]))


def maintain_old_work_lane(request) -> dict:
    from ..memory_store.retention_models import MemoryRetentionPolicy
    from ..memory_store.retention_scan import _load_policy

    idle = {"cursor": request.cursor, "complete": True, "items": 0, "bytes": 0}
    if os.name == "nt":
        return {**idle, "deferred_reason": "posix_only"}
    policy, error = _load_policy(request.home.owner_retention_json)
    if error is not None:
        return {**idle, "errors": [{"code": error.error_code}]}
    if request.legal_hold or policy.legal_hold or policy.legal_hold_task_ids:
        return {**idle, "deferred_reason": "legal_hold"}
    days = policy.completed_task_days
    if days == MemoryRetentionPolicy.completed_task_days:
        days = UNUSED_TASK_DAYS
    if days <= 0:
        return {**idle, "deferred_reason": "kept_forever"}
    today = date.fromtimestamp(request.now)
    cursor = dict(request.cursor)
    if "day" not in cursor:
        if cursor.get("through") == today.isoformat():
            return idle
        cursor = {"day": today.isoformat(), "through": cursor.get("through", "")}
    step = _Slice(request, days)
    done = cursor.get("emptied", False) or _empty_trash(step, today, policy.trash_days)
    if done:
        cursor["emptied"] = True
        done = _look_through(step, cursor, days)
    if step.moved:
        logger.info("OLD_WORK_MOVED owner=%s moved=%s", request.home.owner_id, step.moved)
    if done and cursor.get("told"):
        try:
            _tell(request.home, cursor, policy.trash_days)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:  # keep: 聊天库读不了时提示发不出去，清理照常收尾。
            step.failed(type(exc).__name__, ("conversations",))
    return {"cursor": {"through": cursor["day"]} if done else cursor, "complete": done, "items": step.items, "bytes": step.bytes,
            "deleted_items": step.emptied, "retired_task_trees": step.moved, "freed_bytes": step.freed,
            "backlog": int(not done), "errors": step.errors}
