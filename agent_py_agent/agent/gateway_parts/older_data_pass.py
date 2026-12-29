"""升级以后第一次启动：开门以前先替大家把旧版留下的数据转好，几个人一起转；到点还没转完的，开门以后在后台接着转，一次一个人。"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import wait
from contextlib import suppress
from functools import partial
from itertools import chain
from pathlib import Path
from types import SimpleNamespace

from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..conversation.message_scan import take_over_older_dedupes
from ..conversation.observation_index import ensure_storage_obs_db_active
from ..conversation.store import ConversationStore
from ..conversation.store_guidance_ledger import GuidanceLedger
from ..conversation.store_layout import ConversationStorage
from ..conversation.store_wake_publication import initialize_task_responsibility_index
from ..memory_archive.tokens import take_over_older_token_ledgers
from ..owner_wake_discovery import discover_owner_home_page
from ..runtime_db.schema import runtime_db_path
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from ..user_space.kept_file_families import families_for_scope
from ..user_space.storage_lanes import owner_conversation_roots
from ..user_space.storage_migration import is_speaking
from .history_ledger import ensure_owner_gateway_history

_LOGGER = logging.getLogger(__name__)
# 所有人都转完以后在网关库里记的那一笔。退回旧版时它和别的“已进库”标记一起擦掉，下次升级会再转一遍。
_EVERYBODY_DONE = "gw_older_data_done"
# 旧版留下的空锁也都收完以后记的另一笔。空锁谁都不碍，开门以后才收；两笔分开记，上一版已经转完的机器就只收空锁。
_LOCKS_DONE = "gw_older_locks_done"
# 转完一类最多歇这么久再转下一类：正等着写这个人的库的线程，SQLite 让它最多隔 0.1 秒看一次，不歇它就一直抢不到。
_GIVE_WAY_SECONDS = 0.15  # measured: 12-26 SQLite 忙等的间隔从 1 毫秒加到 100 毫秒封顶；歇 0.15 秒，等着的人一定轮得到
# 开门以前最多转这么久。转不完就开门，等于让还没转的人开口时自己等；安装程序等得比这更久，见 installer 的 _UPDATE_START_READY_SECONDS。
_BEFORE_OPENING_SECONDS = 900  # measured: 12-26 真实主账号（190 万个旧文件）一个人约一分钟，四个人一起转；五十个这么大的约十几分钟
# 第一轮每个人每样最多转这么久，转不完先放下、排到后面：数据不多的人先都好，不让几个数据特别多的占满了手、别人一个都轮不到。
_FIRST_TURN_SECONDS = 10  # measured: 12-26 普通的人一两秒；八个数据特别多的一起来，到 300 秒时十个普通的人还一个都没轮到
# 到点以后，手上那一小块最多再等这么久。盘卡死、线程回不来的，不等它，照常开门。
_LAST_PIECE_SECONDS = 60  # measured: 12-26 一类数据最后落盘那一下，每秒只写 28 MB 的盘上也不到 10 秒
# 开门以前同时替几个人转：每个人八个读者、一个写手。
_PEOPLE_AT_ONCE_COUNT = 4  # measured: 12-26 见 before_opening
# 等上一个人的原件删完、等正在说话的人说完，都隔这么久看一次。
_LOOK_AGAIN_SECONDS = 0.5  # measured: 12-26 一个人二十六万份原件要删几十秒，一句话多半几秒


# 函数用途: 这个人最近一次用是什么时候：看他那个库最后一次写入。
def _last_used(home: Path) -> float:
    seen = 0.0
    for name in ("", "-wal"):
        try:
            seen = max(seen, Path(f"{runtime_db_path(home)}{name}").stat().st_mtime)
        except FileNotFoundError:  # absent: 他还没有库，或者库旁边没有 -wal，按没用过排在后面
            continue
        except OSError as exc:  # keep: 这里只为排先后；他的文件夹看不了只影响他自己，轮到转他的时候再记
            _LOGGER.warning("OLDER_DATA_PASS_ORDER_UNKNOWN home=%s reason=%s", home.name, type(exc).__name__)
    return seen


def _stores(home: Path) -> list[ConversationStore]:
    roots = owner_conversation_roots(SimpleNamespace(owner_home_dir=home, owner_workspace_dir=home / "workspace"))
    return [ConversationStore(root, initialize=False) for root in roots]


# 函数用途: 他开口就要等的那些旧数据，走的都是他自己开口时会走的入口；每转完一项交回来一次。
def _needed_to_answer(home: Path) -> Iterator[None]:
    stores = _stores(home)
    steps: Iterator[Callable[[], object]] = chain(
        (partial(kept_files.take_over_family, home, family) for family in families_for_scope("user")),
        (partial(ensure_owner_gateway_history, home), partial(take_over_older_token_ledgers, home)),
        (GuidanceLedger(store.storage).pending_index().ensure_db_active for store in stores),
        chain.from_iterable((
            partial(initialize_task_responsibility_index, store.storage), store.threads.take_over_older,
            store.session_tasks.take_over_older, partial(ensure_storage_obs_db_active, store.storage),
        ) for store in stores),
    )
    for step in steps:
        step()
        yield


# 函数用途: 量最大、开口只用得到自己那一份的两样：用量账和聊天的去重索引，一批一批转。
def _the_rest(home: Path) -> Iterator[None]:
    for store in _stores(home):
        yield from store.model_usage.take_over_older()
    yield from take_over_older_dedupes(home)


def _clear_folder(home: Path, parts: tuple[str, ...], *, children: frozenset[str] | None = None) -> Iterator[int]:
    """收走一个记录目录里的旧空锁，每个目录交回来一次收了几把。先列完再删，避免删一项让目录流漏掉下一项。"""
    try:
        directory = open_directory_beneath(home, parts, require_dir_fd=True)
    except FileNotFoundError:  # absent: 这一户没有这类记录目录，清锁无需新建
        return
    except (NoFollowPathError, NotADirectoryError) as exc:  # keep: 被换成链接或文件的目录不进
        _LOGGER.warning("OLDER_LOCK_DIRECTORY_SKIPPED path=%s reason=%s", home.joinpath(*parts), exc)
        return
    removed = 0
    try:
        locks = []
        with os.scandir(directory) as entries:
            for entry in entries:
                kept_files._leave_if_asked()
                name = entry.name
                if name.endswith(".lock") and len(name) > 5 and entry.is_file(follow_symlinks=False):
                    locks.append((name, entry.inode()))
                elif ((children is None or name in children) and parts[-1] != "tasks"
                      and name not in {"work", "workspace", "blobs", "tool_outputs", "artifacts"}
                      and (name != "runs" or parts == ("memory_archive",)) and entry.is_dir(follow_symlinks=False)):
                    yield from _clear_folder(home, (*parts, name))
        for name, inode in locks:
            kept_files._leave_if_asked()
            try:
                removed += kept_files.retire_empty_lock_at(directory, name, inode)
            except OSError as exc:  # keep: 有一把锁打不开就留在原处，继续收其余的
                _LOGGER.warning("OLDER_LOCK_KEPT path=%s reason=%s", home.joinpath(*parts, name), exc)
    finally:
        os.close(directory)
    yield removed


def _clear_old_locks(home: Path, gateway: Path) -> Iterator[None]:
    if os.name != "posix":
        return
    # 工作区只认会话库和网关已登记的记录目录，不能从 workspace 或运行工作目录往下扫。
    roots = owner_conversation_roots(SimpleNamespace(owner_home_dir=home, owner_workspace_dir=home / "workspace"))
    places = []
    for root in {home / "conversations", *roots}:
        storage = ConversationStorage(root, initialize=False)
        folders = frozenset(path.relative_to(root).parts[0] for path in storage.managed_dirs()) | {
            "agent_transcript_events", "subagent_tool_approvals", "input_receipts", "snapshots"}
        places.append(_clear_folder(home, root.relative_to(home).parts, children=folders))
    places += [_clear_folder(home, parts) for parts in (
        ("memory_archive",), ("data", "context"), ("data", "channel-delivery"))]
    records = {family.relative_dir[0] for family in families_for_scope("gateway")}
    anchor = home if gateway.is_relative_to(home) else gateway
    places += [_clear_folder(anchor, (*gateway.relative_to(anchor).parts, folder))
               for folder in records | {"client_outbox", "control_operations", "terminal_closeout_intents"}]
    removed = 0
    for count in chain.from_iterable(places):
        removed += count
        yield
    _LOGGER.info("OLDER_LOCKS_REMOVED home=%s count=%d", home.name, removed)


_Part = Callable[[Path], Iterator[None]]
_Work = tuple[Path, _Part]
# 转一个人的时候会碰到的错：只影响他自己，记下来接着转别人。
_ONLY_THIS_ONE = (OSError, ValueError, TypeError, KeyError, RuntimeError, DataCorruptionError, sqlite3.Error)


# 函数用途: 要做的活排成一队：先是每个人开口要等的，再是每个人量大的那两样。
def _all_work(people: list[Path]) -> deque[_Work]:
    return deque(chain(((home, _needed_to_answer) for home in people), ((home, _the_rest) for home in people)))


# LLM: 旧数据本来是谁开口就当场替谁转。用得久的人有几十万份，开口那一刻才转要等几分钟；几个人一起来互相挤，还会等到超时。
#   所以网关一就绪就由这一个线程先转：先把每个人开口要等的那些转好，再回头转每个人量大的那两样；最近用过的人排在前面。
#   他抢先开口：这里马上停手，把写权让给他，他要用哪样就由他那句话当场转哪样；把他排到最后，等他说完再接着转。
#   量过：不停手的话，一句话要写一百来次，次次都排在这里的一批后面，第一句等了 42 秒。
#   一个人的原件删完了才轮到下一个，等着删的名单不会越积越多。
#   一个人没转成（正忙、读盘出错、里面有坏的），排到最后再试一次；还不成就留给他自己第一次用的时候，下次启动也会再来。
# 函数用途: 网关启动后跑一遍就结束的后台转换；全部转完以后的启动只看一眼标记。
class OlderDataPass:
    def __init__(self, gateway_root: Path, owners_dir: Path, main_home: Path | None, tell: Callable[[str], None]) -> None:
        self._gateway_root = Path(gateway_root)
        self._owners_dir = Path(owners_dir)
        self._main_home = main_home
        self._tell = tell
        self._left: deque[_Work] | None = None  # 开门以前没转完的；没有那一段的，从头排
        self._listed: list[Path] | None = None  # 开门以前已经列好的名单
        self._all_listed = True  # 有文件夹列不出来，就不能说所有人都转完了

    def _people(self, stop: threading.Event) -> list[Path]:
        homes = {} if self._main_home is None else {Path(self._main_home): None}
        after = None
        while not stop.is_set():
            page = discover_owner_home_page(self._owners_dir, after_cursor=after)
            homes.update(dict.fromkeys(Path(target.home_dir) for target in page.targets))
            self._all_listed = self._all_listed and not page.incomplete
            after = page.next_cursor
            if after is None:
                break
        return sorted(homes, key=_last_used, reverse=True)

    def _is_done(self, what: str) -> bool:
        return kept_files.is_name_marked(self._gateway_root, what, scope="gateway")

    # 函数用途: 收走一个人的旧空锁。网关自己的锁算在主账号名下，网关的目录可能不在他家里。
    def _old_locks(self, home: Path) -> Iterator[None]:
        gateway = self._gateway_root if home == self._main_home else home / "workspace/runtime/services/gateway"
        return _clear_old_locks(home, gateway)

    def _note_done(self, what: str) -> None:
        if not self._all_listed:
            return
        try:
            kept_files.adopt_tables(self._gateway_root, what, scope="gateway",
                                    found=lambda: False, install=lambda _conn, _first, _older: None)
        except _ONLY_THIS_ONE as exc:  # keep: 数据都接好了，只是这一笔没记上，不能为它不开门；下次启动会再看一遍
            _LOGGER.warning("OLDER_DATA_PASS_NOT_NOTED reason=%s: %.300s", type(exc).__name__, exc)

    # 函数用途: 替一个人做一样活。做完交回真；要停手就停手交回假，手上没写完的那一类整笔撤掉；没做成的记一笔，交回空。
    def _take_over(self, one: _Work, leaving: Callable[[], bool], rest: Callable[[float], object]) -> bool | None:
        home, work = one
        if leaving():
            return False
        started = time.monotonic()
        try:
            with kept_files.leave_when(leaving):
                for _ in work(home):
                    if leaving():
                        return False
                    rest(min(time.monotonic() - started, _GIVE_WAY_SECONDS))
                    started = time.monotonic()
        except kept_files.TakeOverStopped:  # keep: 要停机、到点了或者他开口了，写到一半的已经整笔撤掉；没做完就照实交回
            return False
        except _ONLY_THIS_ONE as exc:  # keep: 一个人没转成只影响他自己；以后还会再试，再不成就留给他第一次用的时候
            _LOGGER.warning("OLDER_DATA_PASS_LEFT_ONE reason=%s: %.300s", type(exc).__name__, exc)
            return None
        return True

    # LLM: 开门以前没有人在说话，也没有别的后台跟着抢，几个人的一起转最快；安装程序正等着网关就绪，所以到点就开门，剩下的交给 run。
    #   数据全接好就开门，不等原件收完：收原件时谁都不用等，有的系统删几十万份文件要几分钟。
    #   checkpoint 在有人要取消这次启动时抛出：几个人手上没写完的都整笔撤掉，再往外抛。
    #   转旧数据出什么错都不能挡着开门：名单列不出来、线程回不来，都记下来照常开门，没转的由后台或者他第一次用的时候接着转。
    # 函数用途: 第一次从旧版升上来，开门以前替大家转旧数据，最多转 _BEFORE_OPENING_SECONDS 秒；都转过的机器只看一眼标记。
    def before_opening(self, checkpoint: Callable[[str], None]) -> None:
        started, stop = time.monotonic(), threading.Event()
        try:
            if self._is_done(_EVERYBODY_DONE):
                return
            people = self._listed = self._people(stop)
        except _ONLY_THIS_ONE as exc:  # keep: 名单列不出来不能挡着开门；开门以后后台再列一次
            _LOGGER.error("OLDER_DATA_PASS_NOT_LISTED reason=%s: %.300s", type(exc).__name__, exc)
            return
        parts: tuple[_Part, ...] = (_needed_to_answer, _the_rest)
        # 同一人的两轮共用一个库。先交回前半轮的冷快照，后半轮才能写入并回填。
        waiting = {_needed_to_answer: deque(people), _the_rest: deque()}
        long_ones, left, kinds, in_hand = set(), [], [], set()
        self._tell(f"status=before_opening people={len(people)} at_most_seconds={_BEFORE_OPENING_SECONDS}")

        def leaving() -> bool:
            return stop.is_set() or time.monotonic() - started >= _BEFORE_OPENING_SECONDS

        def next_one() -> _Work | None:
            for part in parts:
                with suppress(IndexError):  # absent: 这一排的最后一个刚被另一个线程拿走，看下一排
                    return waiting[part].popleft(), part
            return None

        def work_off() -> None:
            while not leaving() and (one := next_one()) is not None:
                in_hand.add(one)
                until = math.inf if one in long_ones else time.monotonic() + _FIRST_TURN_SECONDS
                finished = self._take_over(one, lambda until=until: leaving() or time.monotonic() >= until, kinds.append)
                in_hand.discard(one)  # 先放下再排回去：排回去以后别的线程马上可能拿走，那时再擦就擦掉了它的
                if finished is False and not leaving():
                    long_ones.add(one)
                    waiting[one[1]].append(one[0])
                    continue
                if not finished:
                    left.append(one)
                if one[1] is _needed_to_answer:
                    waiting[_the_rest].append(one[0])

        # 函数用途: 此刻还没转完的活：排着的、没转成的、正在手上的。
        def not_finished() -> list[_Work]:
            pending = [*((home, part) for part in parts for home in waiting[part].copy()), *in_hand.copy()]
            # 到点交接时，前半轮还在排队或手上的人，后半轮也要一并交给后台。
            return [*pending, *left.copy(), *((home, _the_rest) for home, part in pending if part is _needed_to_answer)]

        at_once = min(_PEOPLE_AT_ONCE_COUNT, max(1, (os.process_cpu_count() or 1) // 4))
        hands = DurableDaemonThreadPoolExecutor(at_once, thread_name_prefix="older-data")
        working = [hands.submit(work_off) for _ in range(at_once)]
        try:
            while wait(working, timeout=_LOOK_AGAIN_SECONDS).not_done and not leaving():
                ready = len(people) - len({home for home, _part in not_finished()})
                checkpoint(f"正在把旧版留下的数据接进数据库：{len(people)} 个人里转完了 {ready} 个，一共接好了 {len(kinds)} 类")
        finally:
            stop.set()
            finished, stuck = wait(working, timeout=_LAST_PIECE_SECONDS)
            hands.shutdown(wait=not stuck)
        broken = [error for error in (one.exception() for one in finished) if error is not None]
        for error in broken:
            _LOGGER.error("OLDER_DATA_PASS_BROKE reason=%s", type(error).__name__, exc_info=error)
        if stuck:
            _LOGGER.error("OLDER_DATA_PASS_STUCK threads=%d", len(stuck))
        # 没回来的线程手上那一样也算没转完，后台再转一次：它后来真转完了，再转就只是看一眼。
        self._left = deque(sorted(not_finished(), key=lambda one: parts.index(one[1])))
        self._all_listed = self._all_listed and not broken  # 有人转到哪里说不清，下次启动再看一遍
        if not self._left and not kept_files.originals_waiting():
            self._note_done(_EVERYBODY_DONE)
        self._tell(f"status=opening seconds={time.monotonic() - started:.0f} left_for_later={len(self._left)}")

    # 函数用途: 开门以后把还没转的接着转完，再收旧空锁，一次一个人；他正在说话就先放下，排到最后。
    def run(self, stop: threading.Event) -> None:
        if self._is_done(_LOCKS_DONE):  # 最后才记的一笔，有它就都好了
            return
        started = time.monotonic()
        people = self._people(stop) if self._listed is None else self._listed
        waiting = self._left
        if waiting is None:
            waiting = deque() if self._is_done(_EVERYBODY_DONE) else _all_work(people)
        waiting.extend((home, self._old_locks) for home in people)
        not_ready = sum(work is _needed_to_answer for _home, work in waiting)
        self._tell(f"status=started left={len(waiting)}")
        failed, held, put_off = set(), 0, 0
        while waiting and not stop.is_set():
            home, work = one = waiting.popleft()
            finished = self._take_over(one, lambda home=home: stop.is_set() or is_speaking(home), stop.wait)
            put_off = put_off + 1 if finished is False else 0
            if finished:
                not_ready -= work is _needed_to_answer
                if work is _needed_to_answer and not not_ready:
                    self._tell(f"status=everybody_answers_at_once seconds={time.monotonic() - started:.0f}")
            elif finished is None and one in failed:  # 试了两次都没成，留给他第一次用的时候
                held += 1
            else:
                failed.update([one] if finished is None else [])
                waiting.append(one)
                if put_off >= len(waiting):  # 剩下的人都在说话
                    stop.wait(_LOOK_AGAIN_SECONDS)
                    put_off = 0
        while kept_files.originals_waiting() and not stop.wait(_LOOK_AGAIN_SECONDS):  # 原件也收完了才算转完
            continue
        if stop.is_set():
            self._tell(f"status=stopped seconds={time.monotonic() - started:.0f} left={len(waiting)}")
            return
        if not held:
            self._note_done(_EVERYBODY_DONE)
            self._note_done(_LOCKS_DONE)
        self._tell(f"status=done seconds={time.monotonic() - started:.0f} left_for_first_use={held}")
