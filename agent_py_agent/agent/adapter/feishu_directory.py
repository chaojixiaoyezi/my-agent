# LLM: 飞书不让机器人按姓名搜人，所以通知机器人自己存一份公司通讯录，只有 union_id、姓名和部门名称；手机号、邮箱、open_id 读到也不存。
#   整份读完才换上新的，读到一半、被停掉或崩溃时照旧用原来那份。姓名、部门和编号只写进这个文件和给用户的回答，日志里只有条数和数字码。
# 模块用途: 按姓名找可以用通知机器人通知的人；没人按姓名找人时不读飞书，也不建文件。
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import closing
from contextvars import Context
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from itertools import groupby
from pathlib import Path
from urllib.parse import quote, urlencode

from ..common.cancellation import raise_if_cancelled, register_cancellation_callback
from ..common.directory_lock import locked_private_directory
from ..common.nofollow_fs import create_private_file_beneath
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..concurrency.retry import apply_retry_jitter
from ..concurrency.work_item_pool import TOOL_WAIT_POOL
from ..contracts.model_call_ledger import model_call_admission_closure
from ..delivery.registry import NOTIFY_CHANNEL
from ..io.sqlite_pool import open_budgeted_sqlite
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from .feishu_provider_facts import FeishuProviderFactError, _contact_data
from .feishu_user_history import SearchLimits

_LOGGER = logging.getLogger(__name__)

# 通讯录所在目录，相对共享数据根；path_access_policy 按同一个位置挡住模型的文件工具和命令。
_DIRECTORY_PARTS = ("data", "feishu-directory")
_SYNC_LOCK = ".sync.lock"
# measured: 12-22 本机替身，2 万人、1500 个部门读一遍要 1531 次调用，所以整份重读一天最多一次。
# 通讯录读完后多少秒内直接用；超过后先用旧的回答，同时重读。
_DIRECTORY_FRESH_SECONDS = 24 * 3600
# measured: 12-22 飞书文档，这几个接口每页最多 50 条。
# 读通讯录时每页的条数。
_CONTACT_PAGE_SIZE = 50
# measured: 12-22 替身每次答复慢 0.3 秒（真机 0.3–0.6 秒，见 SearchLimits.MAX_RESULTS），5 路每分钟 883 次，不超过飞书每个接口每分钟 1000 次。
# 同时读几页通讯录。
_CONTACT_CALLS_AT_ONCE_COUNT = 5
# measured: 12-22 真机整份读三次，两次因为一页没有答复而中断；飞书文档的限流窗口是一分钟，这几次等待合计 63 秒，等得过去。
# 一页没有答复或飞书说太快时，再读这一页之前依次等待的秒数；等完还是读不到，这次就算没读成。
_PAUSES_BEFORE_ASKING_AGAIN_SECONDS = (1, 2, 4, 8, 16, 32)
_TOO_FAST_CODES = frozenset({429, 99991400})
# 通讯录权限范围不是全员时，飞书拒绝读根部门。
_OUTSIDE_RANGE_CODES = frozenset({40004, 40014, 41050})
# 部门太大，飞书不肯一次列出它下面的所有层级。
_DEPARTMENT_TOO_BIG_CODE = 43010
_UNKNOWN_DEPARTMENT = "部门未知"
_SCHEMA = (
    "CREATE TABLE sync (finished_at REAL NOT NULL, whole_company INTEGER NOT NULL)",
    "CREATE TABLE people (union_id TEXT PRIMARY KEY, name TEXT NOT NULL) WITHOUT ROWID",
    "CREATE TABLE workplaces (union_id TEXT, department TEXT, PRIMARY KEY (union_id, department)) WITHOUT ROWID",
    # shown 是飞书里的写法；ending 是倒过来的 spelling，用来找结尾相同的姓名。
    "CREATE TABLE names (spelling TEXT, union_id TEXT, shown TEXT NOT NULL, ending TEXT NOT NULL,"
    " PRIMARY KEY (spelling, union_id)) WITHOUT ROWID",
    "CREATE INDEX names_by_ending ON names (ending)",
)


@dataclass(frozen=True)
class Person:
    """一个可以用通知机器人找到的人；label 是给人看的称呼，例如“张三”或“尾号 1234”。"""

    union_id: str = field(repr=False)
    label: str
    source: str


@dataclass(frozen=True)
class DirectoryLookup:
    """按姓名找人的结果；除了 found，reason 都写明原因和该怎么办。

    found 一个人；ambiguous 几个同名的人，label 带部门；none 没有这个人；no_permission 通知机器人缺权限；
    syncing 通讯录还没读完；unavailable 这次查不了。
    """

    status: str
    people: tuple[Person, ...] = field(default=(), repr=False)
    reason: str = field(default="", repr=False)


# 没读成通讯录时的（状态，原因）。
_BROKEN_OFF = ("unavailable", "读公司通讯录时出错，原因在 Gateway 日志里，请告诉管理员")
_CANNOT_SAVE = ("unavailable", "公司通讯录存不进本机的数据目录，多半是磁盘满了或没有写权限，请管理员检查")
_STOPPING = ("unavailable", "Gateway 正在停止，公司通讯录没有读完，请等它重新启动后再试")
_PERMISSIONS = (
    "按姓名找人要给通知机器人开三项权限：contact:contact.base:readonly（读通讯录）、contact:user.base:readonly（姓名）、"
    "contact:department.base:readonly（部门名称，用来分清同名的人），通讯录权限范围选全员。请管理员在飞书开放平台补上缺的并发布新版本")


# 函数用途: 通讯录现在用不了时的回答；手机号和邮箱不靠通讯录，随时可以用。
def _not_now(status: str, reason: str) -> DirectoryLookup:
    return DirectoryLookup(status, reason=reason + "。急的话现在给手机号或邮箱")


# LLM: 先用现有的通讯录回答；没有，或者在过了一天的里面找不到，才等这次重读。等的时间从重读开始算，同一次重读里再问多少个名字也只等一份。
# 函数用途: 按姓名、英文名或别名找人，写法要和飞书里完全一样；有同名的人时可以写成“张三（研发部）”。
def find_by_name(agent: object, name: str) -> DirectoryLookup:
    adapter = agent.delivery_service.registry.adapter_for(NOTIFY_CHANNEL)
    if adapter is None:
        return DirectoryLookup("unavailable", reason="还没有配置通知机器人，不能通知别人，也不能按姓名找人")
    directory = _Directory(agent.home_paths.root, adapter.app_id)
    known = directory.find(name)
    if known is None or known.old:
        sync = _join_sync(adapter, directory)
        if known is None or not known.lookup.people:
            if not sync.wait():
                return _not_now("syncing", sync.progress())
            if sync.failure is not None:
                return _not_now(*sync.failure)
            known = directory.find(name)
    return known.lookup if known is not None else _not_now(*_BROKEN_OFF)


# LLM: 通知机器人的配置只在重启时生效，所以 Gateway 每次启动核对一次；删不掉只记日志，不挡启动。
# 函数用途: 删掉不再使用的通讯录：没有配置通知机器人时全删，换过机器人时删原来那个的。
def forget_unused_directories(agent: object) -> None:
    folder = agent.home_paths.root.joinpath(*_DIRECTORY_PARTS)
    if not folder.exists():
        return
    adapter = agent.delivery_service.registry.adapter_for(NOTIFY_CHANNEL)
    try:
        if adapter is None:
            shutil.rmtree(folder)
            return
        in_use = _Directory(agent.home_paths.root, adapter.app_id).path.stem
        for file in folder.iterdir():
            if file.name != _SYNC_LOCK and file.stem != in_use:
                file.unlink()
    # keep: FEISHU_DIRECTORY_NOT_REMOVED 记进日志；文件原样留着，下次启动再删。
    except OSError as error:
        _LOGGER.warning("FEISHU_DIRECTORY_NOT_REMOVED error_type=%s next_action=next_start", type(error).__name__)


@dataclass(frozen=True)
class _Known:
    """现有的通讯录给出的回答，以及这份通讯录是不是过了一天。"""

    lookup: DirectoryLookup
    old: bool


class _Directory:
    """一个通知机器人的通讯录文件；只整份替换、从不改动，所以查的人不用锁，也不会看到一半。"""

    def __init__(self, home: Path, app_id: str) -> None:
        self.home = home
        # 每个应用一个文件，换了通知机器人就重新读；文件名只用应用编号的摘要。
        self.path = home.joinpath(*_DIRECTORY_PARTS, hashlib.sha256(app_id.encode()).hexdigest()[:16] + ".sqlite3")

    def find(self, name: str) -> _Known | None:
        """还没有通讯录，或者文件坏了时返回 None，由调用方重读。"""
        if not self.path.exists():
            return None
        try:
            with closing(open_budgeted_sqlite(self.path, f"{self.path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
                finished_at, whole_company = db.execute("SELECT finished_at, whole_company FROM sync").fetchone()
                return _Known(_match(db, name, whole_company), abs(time.time() - finished_at) >= _DIRECTORY_FRESH_SECONDS)
        except RuntimeDatabaseDeferred:
            raise
        # keep: FEISHU_DIRECTORY_UNREADABLE 记进日志；坏文件留到重读完整份换掉。
        except sqlite3.DatabaseError as error:
            _LOGGER.warning("FEISHU_DIRECTORY_UNREADABLE sqlite_error=%s next_action=read_again", error.sqlite_errorname)
            return None

    def newer_than(self, moment: float) -> bool:
        return self.path.exists() and self.path.stat().st_mtime > moment


@dataclass(frozen=True)
class _Employee:
    union_id: str
    name: str
    departments: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.name}（{'、'.join(self.departments)}）"

    def works_in(self, department: str) -> bool:
        return _spelling(department) in map(_spelling, (*self.departments, "、".join(self.departments)))


# 函数用途: 去掉两头的空格，把换行和连着的空格并成一个，给人看的姓名和部门都在一行里。
def _one_line(text: str) -> str:
    return " ".join(text.split())


# 函数用途: 把写法统一成比较用的样子：不分大小写、不看多余的空格、括号不分全角半角。
def _spelling(text: str) -> str:
    return _one_line(text).casefold().translate({ord("（"): "(", ord("）"): ")"})


# LLM: 回答里不重复用户写的那段字，里面可能夹着手机号；只列通讯录里的姓名和部门。
# 函数用途: 在通讯录里找写法完全一样的人，并写好找不到或有同名时的说明。
def _match(db: sqlite3.Connection, text: str, whole_company: int) -> DirectoryLookup:
    namesakes: list[_Employee] = []
    found: dict[str, _Employee] = {}
    # “张三（研发部）”可能是研发部的张三，也可能有人的姓名就这么写；两种读法各有一个人时也要问，不能替用户挑。
    for name, department in _readings(text):
        called = _called(db, name)
        found.update((one.union_id, one) for one in called if not department or one.works_in(department))
        namesakes = namesakes or called
    people = list(found.values())
    if len(people) == 1:
        return DirectoryLookup("found", (Person(people[0].union_id, people[0].name, "directory"),))
    if people:
        return DirectoryLookup("ambiguous", tuple(Person(one.union_id, one.label, "directory") for one in people), (
            f"有 {len(people)} 个人叫这个名字：{_listed(people)}。请连部门一起写，例如“{people[0].label}”；"
            "部门也一样或者看不到部门时，请给手机号或邮箱"))
    if namesakes:
        reason = f"这个部门里没有叫这个名字的人。叫这个名字的有：{_listed(namesakes)}。请核对部门，或者给手机号、邮箱"
    else:
        close = _close_names(db, re.split("[(（]", text)[0])
        reason = ("公司通讯录里没有这个姓名，要和飞书里的姓名、英文名或别名写得一样；通讯录一天更新一次，刚入职或刚改名的可能还没有。"
                  + (f"相近的有：{'、'.join(close)}。" if close else "") + "请核对姓名，或者给手机号、邮箱")
    if not whole_company:
        reason += ("。通知机器人只能看到一部分员工，这个人可能不在里面；要能找到所有人，"
                   "请管理员把它的通讯录权限范围改成全员并发布新版本，一天之内生效")
    return DirectoryLookup("none", reason=reason)


# 函数用途: 列出一段字可能的读法：姓名自己也会带括号，所以先把整句当姓名，再从每个左括号起当作部门各试一次。
def _readings(text: str) -> Iterator[tuple[str, str]]:
    text = text.strip()
    yield text, ""
    if text.endswith((")", "）")):
        for bracket in re.finditer("[(（]", text):
            yield text[:bracket.start()], text[bracket.end():-1]


def _called(db: sqlite3.Connection, name: str) -> list[_Employee]:
    rows = db.execute(
        "SELECT union_id, name, department FROM names JOIN people USING (union_id) JOIN workplaces USING (union_id)"
        " WHERE spelling = ? ORDER BY name, union_id, department", (_spelling(name),))
    return [_Employee(union_id, shown, tuple(row[2] for row in places))
            for (union_id, shown), places in groupby(rows, key=lambda row: row[:2])]


def _listed(people: list[_Employee]) -> str:
    return "、".join(one.label for one in people[:10]) + (f" 等 {len(people)} 人" if len(people) > 10 else "")


# LLM: 写错一个字时，姓名的前一半或后一半总有一半是对的，按这两半取出候选再比，不用翻遍全公司。
#   只写了一部分的（飞书里是“大叶子（叶文）”，只写“大叶子”）排在前面。
# 函数用途: 找最多三个写法相近的姓名，给用户核对用；不会当成找到了。
def _close_names(db: sqlite3.Connection, name: str) -> list[str]:
    spelling = _spelling(name)
    if len(spelling) < 2:
        return []
    half, last = (len(spelling) + 1) // 2, chr(0x10FFFF)
    beginning, ending = spelling[:half], spelling[half:][::-1]
    shown = dict(db.execute("SELECT spelling, shown FROM names WHERE spelling BETWEEN ? AND ? OR ending BETWEEN ? AND ?",
                            (beginning, beginning + last, ending, ending + last)))
    close = dict.fromkeys([*(one for one in shown if spelling in one), *get_close_matches(spelling, shown)])
    return [shown[one] for one in close][:3]


class _SyncFailed(Exception):
    """这次没有读成；failure 是告诉用户的（状态，原因），异常文字只有原因码。"""

    def __init__(self, code: str, failure: tuple[str, str]) -> None:
        super().__init__(code)
        self.failure = failure


# 正在进行的重读，以及上一次没读成的原因；一份通讯录各一项。
_SYNCS: dict[Path, _Sync] = {}
_LAST_FAILURES: dict[Path, str] = {}


# 函数用途: 开始重读通讯录；本进程已经在读时就用正在读的那一次。
def _join_sync(adapter: object, directory: _Directory) -> _Sync:
    mine = _Sync(adapter, directory)
    sync = _SYNCS.setdefault(directory.path, mine)
    if sync is mine:
        try:
            sync.work.start()
        except BaseException:
            del _SYNCS[directory.path]
            raise
    return sync


@dataclass(frozen=True)
class _Page:
    """要读的一页；kind 说明里面是什么，path 不带页码。

    staff  一个部门的直属成员，或单独开放的几个人；department 是部门名称。
    tree   一个部门下面所有层级的部门；department 是部门编号。
    level  一批部门，它们下面的还要另外读。
    range  飞书允许通知机器人看的部门和个人。
    """

    kind: str
    path: str
    department: str = ""
    token: str = ""


def _staff_of(department_id: str, name: str) -> _Page:
    return _Page("staff", "/contact/v3/users/find_by_department?" + urlencode({
        "department_id": department_id, "department_id_type": "open_department_id", "user_id_type": "union_id",
        "page_size": _CONTACT_PAGE_SIZE}), name)


def _below(department_id: str, *, all_levels: bool) -> _Page:
    return _Page("tree" if all_levels else "level", f"/contact/v3/departments/{quote(department_id, safe='')}/children?" + urlencode({
        "department_id_type": "open_department_id", "fetch_child": "true" if all_levels else "false",
        "page_size": _CONTACT_PAGE_SIZE}), department_id)


# 从根部门读起；飞书只在通讯录权限范围是全员时才允许，不是时改从允许看的部门和个人读。
_ROOT_DEPARTMENT = "0"
_ROOT_STAFF = _staff_of(_ROOT_DEPARTMENT, "公司直属")
_VISIBLE_RANGE = _Page("range", "/contact/v3/scopes?" + urlencode({
    "department_id_type": "open_department_id", "user_id_type": "union_id", "page_size": _CONTACT_PAGE_SIZE}))


# 函数用途: 把飞书允许看的部门和个人各拼成一批去读；一页最多 50 个编号，正好是一批的上限。
def _visible_pages(data: dict) -> list[_Page]:
    departments, people = data.get("department_ids"), data.get("user_ids")
    pages = []
    if departments:
        pages.append(_Page("level", "/contact/v3/departments/batch?" + urlencode(
            [("department_id_type", "open_department_id"), *(("department_ids", one) for one in departments)])))
    if people:
        pages.append(_Page("staff", "/contact/v3/users/batch?" + urlencode(
            [("user_id_type", "union_id"), *(("user_ids", one) for one in people)]), _UNKNOWN_DEPARTMENT))
    return pages


# LLM: 同一台机器同时只读一遍：本进程里大家等同一个 _Sync，别的进程由目录锁排队，轮到时发现刚读完一份就不再读。
#   锁只挡另一次重读，查名字从不取它；进程没了，系统会放开它。读在工具等待池的守护线程上，Gateway 停止时不等它。
# 类用途: 把公司通讯录整份读进一个新文件，读完再换上。
class _Sync:
    def __init__(self, adapter: object, directory: _Directory) -> None:
        self.adapter, self.directory = adapter, directory
        self.asked_at = time.time()
        # 和按关键字搜消息一样，一次工具调用最多等飞书这么久；读不完就留在后台继续读。
        self.wait_until = time.monotonic() + SearchLimits.BUDGET_SECONDS
        self.failure: tuple[str, str] | None = _BROKEN_OFF
        self.whole_company = True
        self.pages = self.lists_found = self.lists_read = 0
        self.departments: set[str] = set()
        self.over = threading.Event()
        # 空的 Context：不带上发起人的取消、权限和连接，他走了也接着读。
        self.work = TOOL_WAIT_POOL.prepare(self._run, context=Context())

    def wait(self) -> bool:
        """等到读完，或等满时间；用户停止时立即结束等待。返回是不是读完了（包括没读成）。"""
        woken = threading.Event()
        self.work.add_settled_callback(woken.set)
        with register_cancellation_callback(woken.set):
            woken.wait(max(0.0, self.wait_until - time.monotonic()))
        raise_if_cancelled()
        return self.work.done()

    def progress(self) -> str:
        read = f"，已经读完 {self.lists_read} 个部门，共 {self.lists_found} 个" if self.lists_found else ""
        failure = _LAST_FAILURES.get(self.directory.path)
        return (f"正在从飞书读公司通讯录{read}，读完才能按姓名找人，请过一两分钟再试"
                + (f"。上一次没有读成：{failure}" if failure else ""))

    def _run(self) -> None:
        path, code = self.directory.path, "FEISHU_DIRECTORY_BROKEN_OFF"
        try:
            with locked_private_directory(self.directory.home, relative_parts=_DIRECTORY_PARTS, lock_name=_SYNC_LOCK):
                if not self.directory.newer_than(self.asked_at):
                    self._read_company()
            self.failure = None
            _LAST_FAILURES.pop(path, None)
        except _SyncFailed as error:
            self.failure, code = error.failure, str(error)
        except FeishuProviderFactError as error:
            self.failure, code = _refusal(error), f"{error.reason_code} provider_code={error.provider_code}"
        except (OSError, sqlite3.Error) as error:
            self.failure, code = _CANNOT_SAVE, f"FEISHU_DIRECTORY_NOT_SAVED error_type={type(error).__name__}"
        finally:
            if self.failure is not None:
                _LAST_FAILURES[path] = self.failure[1]
                _LOGGER.warning("%s pages=%d previous_directory=kept", code, self.pages)
            del _SYNCS[path]

    def _read_company(self) -> None:
        started, path = time.monotonic(), self.directory.path
        building = path.with_suffix(".building")
        # 上一次崩溃时留下的半份。
        building.unlink(missing_ok=True)
        os.close(create_private_file_beneath(self.directory.home, (*_DIRECTORY_PARTS, building.name)))
        try:
            with closing(open_budgeted_sqlite(building)) as db:
                # 没读完就整个删掉，不需要能回滚的日志；每页写完就提交，等飞书时没有开着的写事务，最后一次提交才落盘。
                db.execute("PRAGMA journal_mode=OFF")
                db.execute("PRAGMA synchronous=OFF")
                for statement in _SCHEMA:
                    db.execute(statement)
                self._read_pages(db)
                people, = db.execute("SELECT count(*) FROM people").fetchone()
                if not people:
                    raise _SyncFailed("FEISHU_DIRECTORY_NOBODY_VISIBLE",
                                      ("no_permission", "通知机器人的通讯录权限范围里一个人都没有。" + _PERMISSIONS))
                db.execute("PRAGMA synchronous=FULL")
                with db:
                    db.execute("INSERT INTO sync VALUES (?, ?)", (time.time(), self.whole_company))
            os.replace(building, path)
        finally:
            building.unlink(missing_ok=True)
        _LOGGER.info("FEISHU_DIRECTORY_READ people=%d departments=%d pages=%d seconds=%.1f whole_company=%s",
                     people, len(self.departments), self.pages, time.monotonic() - started, self.whole_company)

    # LLM: 读到一页写一页，内存里只有正在读的几页和还没读的部门的编号、名称；没读完就结束时，还在等的几页不再重试。
    # 函数用途: 同时读几页通讯录，直到没有要读的。
    def _read_pages(self, db: sqlite3.Connection) -> None:
        pages, reading, self.lists_found = deque([_ROOT_STAFF]), {}, 1
        calls = DurableDaemonThreadPoolExecutor(max_workers=_CONTACT_CALLS_AT_ONCE_COUNT, thread_name_prefix="feishu-directory")
        try:
            while pages or reading:
                while pages and len(reading) < _CONTACT_CALLS_AT_ONCE_COUNT:
                    page = pages.popleft()
                    reading[calls.submit(self._call, page)] = page
                for call in wait(reading, return_when=FIRST_COMPLETED).done:
                    page = reading.pop(call)
                    try:
                        pages.extend(self._keep(db, page, call.result()))
                    except FeishuProviderFactError as error:
                        pages.append(self._other_way(page, error))
        finally:
            self.over.set()
            calls.shutdown(wait=False, cancel_futures=True)

    # LLM: 读通讯录不改任何东西，一页没读到时可以等一等再读同一页，不因为断一次线就丢掉已经读的几百页；飞书明确拒绝的立即结束这次重读。
    # 函数用途: 从飞书读一页；Gateway 开始停止后不再发请求。
    def _call(self, page: _Page) -> dict:
        path = page.path + (f"&page_token={quote(page.token, safe='')}" if page.token else "")
        for pause in (*_PAUSES_BEFORE_ASKING_AGAIN_SECONDS, None):
            if model_call_admission_closure() is not None:
                break
            try:
                return _contact_data(self.adapter, "GET", path, {})
            except FeishuProviderFactError as error:
                if pause is None or not self._no_answer(error):
                    raise
                _LOGGER.info("FEISHU_DIRECTORY_ASKED_AGAIN reason=%s provider_code=%s pause_seconds=%d",
                             error.reason_code, error.provider_code, pause)
            if self.over.wait(apply_retry_jitter(pause)):
                break
        raise _SyncFailed("FEISHU_DIRECTORY_STOPPED", _STOPPING)

    # 函数用途: 分清“没有答复”和“拒绝”：断线、超时、飞书自己出错和说太快都算没有答复；没拿到访问凭证时，只有飞书不认才算拒绝。
    def _no_answer(self, error: FeishuProviderFactError) -> bool:
        if error.reason_code == "FEISHU_PROVIDER_AUTH_UNAVAILABLE":
            return self.adapter.credential_facts()["state"] != "refused"
        if error.reason_code == "FEISHU_PROVIDER_HTTP_REJECTED" and error.provider_code >= 500:
            return True
        return error.reason_code == "FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE" or error.provider_code in _TOO_FAST_CODES

    # 函数用途: 把读到的一页写进新通讯录，返回因此还要读的页。
    def _keep(self, db: sqlite3.Connection, page: _Page, data: dict) -> list[_Page]:
        self.pages += 1
        # 没有内容时飞书不给 items。
        items = data.get("items") or []
        if page.kind == "staff":
            self._add_staff(db, items, page.department)
            following = [_below(_ROOT_DEPARTMENT, all_levels=True)] if page == _ROOT_STAFF else []
            self.lists_read += not data.get("has_more")
        elif page.kind == "range":
            following = _visible_pages(data)
        else:
            following = self._departments(items, below_too=page.kind == "level")
        self.lists_found += sum(one.kind == "staff" for one in following)
        if data.get("has_more"):
            if data["page_token"] == page.token:
                raise FeishuProviderFactError("FEISHU_PROVIDER_RESPONSE_INVALID", stage="contact")
            following.append(replace(page, token=data["page_token"]))
        return following

    def _departments(self, items: list[dict], *, below_too: bool) -> list[_Page]:
        pages = []
        for department in items:
            department_id = department["open_department_id"]
            if department_id not in self.departments:
                self.departments.add(department_id)
                # 没开部门名称的权限时飞书不给 name。
                pages.append(_staff_of(department_id, _one_line(department.get("name") or _UNKNOWN_DEPARTMENT)))
            if below_too:
                pages.append(_below(department_id, all_levels=True))
        return pages

    def _add_staff(self, db: sqlite3.Connection, people: list[dict], department: str) -> None:
        if any("name" not in person for person in people):
            raise _SyncFailed("FEISHU_DIRECTORY_NAMES_NOT_ALLOWED",
                              ("no_permission", "飞书没有给通知机器人看员工的姓名。" + _PERMISSIONS))
        staff = [person for person in people if not _has_left(person)]
        with db:
            db.executemany("INSERT OR IGNORE INTO people VALUES (?, ?)", ((one["union_id"], _one_line(one["name"])) for one in staff))
            db.executemany("INSERT OR IGNORE INTO workplaces VALUES (?, ?)", ((one["union_id"], department) for one in staff))
            db.executemany("INSERT OR IGNORE INTO names VALUES (?, ?, ?, ?)", (
                (spelling, one["union_id"], _one_line(shown), spelling[::-1]) for one in staff
                for shown in (one["name"], one.get("en_name"), one.get("nickname")) if shown and (spelling := _spelling(shown))))

    # 函数用途: 飞书不肯这样读时换一种读法；没有别的读法就让这次重读失败。
    def _other_way(self, page: _Page, error: FeishuProviderFactError) -> _Page:
        if page == _ROOT_STAFF and error.provider_code in _OUTSIDE_RANGE_CODES:
            self.whole_company, self.lists_found = False, 0
            return _VISIBLE_RANGE
        if page.kind == "tree" and error.provider_code == _DEPARTMENT_TOO_BIG_CODE:
            return _below(page.department, all_levels=False)
        raise error


# 没开在职状态的权限时飞书不给 status，这时列出来的都当作在职。
def _has_left(person: dict) -> bool:
    status = person.get("status") or {}
    return bool(status.get("is_resigned") or status.get("is_exited"))


# LLM: 只用固定原因码和飞书的数字码写原因，不带飞书的文字、网址或任何编号。
# 函数用途: 说明飞书为什么没有给通讯录，以及该由谁做什么。
def _refusal(error: FeishuProviderFactError) -> tuple[str, str]:
    number = f"（飞书答复码 {error.provider_code}）" if error.provider_code is not None else ""
    if error.reason_code == "FEISHU_PROVIDER_SCOPE_REQUIRED":
        return "no_permission", f"通知机器人还不能读公司通讯录{number}。{_PERMISSIONS}"
    if error.provider_code in _TOO_FAST_CODES:
        return "unavailable", f"飞书一直说请求太快{number}，公司通讯录没有读完，请过几分钟再试"
    return "unavailable", {
        "FEISHU_PROVIDER_AUTH_UNAVAILABLE": "拿不到通知机器人的飞书访问凭证，请管理员检查它的 App ID、App Secret 和网络",
        "FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE": "连不上飞书，公司通讯录没有读完，请稍后再试",
    }.get(error.reason_code, f"飞书没有给出公司通讯录{number}，请稍后再试")


__all__ = ["DirectoryLookup", "Person", "find_by_name", "forget_unused_directories"]
