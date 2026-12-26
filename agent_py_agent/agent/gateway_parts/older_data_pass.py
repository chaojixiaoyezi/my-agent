"""升级以后，网关一就绪就在后台替大家把旧版留下的数据先转好，一次一个人。"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from functools import partial
from itertools import chain
from pathlib import Path
from types import SimpleNamespace

from ..conversation.message_scan import take_over_older_dedupes
from ..conversation.observation_index import ensure_storage_obs_db_active
from ..conversation.store import ConversationStore
from ..conversation.store_guidance_ledger import GuidanceLedger
from ..conversation.store_wake_publication import initialize_task_responsibility_index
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
# 转完一类最多歇这么久再转下一类：正等着写这个人的库的线程，SQLite 让它最多隔 0.1 秒看一次，不歇它就一直抢不到。
_GIVE_WAY_SECONDS = 0.15  # measured: 12-26 SQLite 忙等的间隔从 1 毫秒加到 100 毫秒封顶；歇 0.15 秒，等着的人一定轮得到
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
    return seen


def _stores(home: Path) -> list[ConversationStore]:
    roots = owner_conversation_roots(SimpleNamespace(owner_home_dir=home, owner_workspace_dir=home / "workspace"))
    return [ConversationStore(root, initialize=False) for root in roots]


# 函数用途: 他开口就要等的那些旧数据，走的都是他自己开口时会走的入口；每转完一项交回来一次。
def _needed_to_answer(home: Path) -> Iterator[None]:
    stores = _stores(home)
    steps: Iterator[Callable[[], object]] = chain(
        (partial(kept_files.take_over_family, home, family) for family in families_for_scope("user")),
        (partial(ensure_owner_gateway_history, home),),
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

    def _people(self, stop: threading.Event) -> list[Path]:
        homes = {} if self._main_home is None else {Path(self._main_home): None}
        after = None
        while not stop.is_set():
            page = discover_owner_home_page(self._owners_dir, after_cursor=after)
            homes.update(dict.fromkeys(Path(target.home_dir) for target in page.targets))
            after = page.next_cursor
            if after is None:
                break
        return sorted(homes, key=_last_used, reverse=True)

    # 函数用途: 替一个人做一样活。做完交回真；要停机或者他开口了就停手交回假，手上没写完的那一类整笔撤掉。
    def _take_over(self, home: Path, work: Callable[[Path], Iterator[None]], stop: threading.Event) -> bool:
        def leaving() -> bool:
            return stop.is_set() or is_speaking(home)

        if leaving():
            return False
        started = time.monotonic()
        try:
            with kept_files.leave_when(leaving):
                for _ in work(home):
                    if leaving() or stop.wait(min(time.monotonic() - started, _GIVE_WAY_SECONDS)):
                        return False
                    started = time.monotonic()
        except kept_files.TakeOverStopped:  # keep: 要停机或他开口了，写到一半的已经整笔撤掉；没做完就照实交回
            return False
        while kept_files.originals_waiting() and not stop.wait(_LOOK_AGAIN_SECONDS):
            continue
        return True

    def run(self, stop: threading.Event) -> None:
        if kept_files.is_name_marked(self._gateway_root, _EVERYBODY_DONE, scope="gateway"):
            return
        started = time.monotonic()
        people = self._people(stop)
        waiting = deque(chain(((home, _needed_to_answer) for home in people), ((home, _the_rest) for home in people)))
        self._tell(f"status=started people={len(people)}")
        failed, held, not_ready, put_off = set(), 0, len(people), 0
        while waiting and not stop.is_set():
            home, work = one = waiting.popleft()
            try:
                finished = self._take_over(home, work, stop)
                put_off = 0 if finished else put_off + 1
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, DataCorruptionError, sqlite3.Error) as exc:  # keep: 一个人没转成只影响他自己；排到最后再试一次，还不成就留给他第一次用的时候
                _LOGGER.warning("OLDER_DATA_PASS_LEFT_ONE again=%s reason=%s: %.300s", one not in failed, type(exc).__name__, exc)
                finished, put_off = one in failed, 0
                held += finished
                failed.add(one)
            if not finished:
                waiting.append(one)
                if put_off >= len(waiting):  # 剩下的人都在说话
                    stop.wait(_LOOK_AGAIN_SECONDS)
                    put_off = 0
            elif work is _needed_to_answer:
                not_ready -= 1
                if not not_ready:
                    self._tell(f"status=everybody_answers_at_once seconds={time.monotonic() - started:.0f}")
        if waiting:
            self._tell(f"status=stopped seconds={time.monotonic() - started:.0f} left={len(waiting)}")
            return
        if not held:
            kept_files.adopt_tables(self._gateway_root, _EVERYBODY_DONE, scope="gateway",
                                    found=lambda: False, install=lambda _conn, _first, _older: None)
        self._tell(f"status=done seconds={time.monotonic() - started:.0f} left_for_first_use={held}")
