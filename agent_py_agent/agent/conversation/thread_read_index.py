"""线程列表的可重建定位投影；原 JSON 和继任发表条件始终是唯一事实源。"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import copy
from itertools import batched
from pathlib import Path

from ..common.opaque_id import is_opaque_id
from ..io.sqlite_connection import sqlite_error_details
from ..runtime_db.schema import one_read_snapshot
from ..user_space import kept_files
from ..user_space.kept_file_families import resolve_kept_dir_ref
from .session_list_index import (
    _REBUILD_BATCH,
    SessionListIndex,
    _is_readonly_fallback_sqlite_error,
    _kept_version,
    _record_probe_repair_hints,
    _resolve_root_path,
    _source_size,
    _stamp,
)

# 列表读一条会话的上限；更大的交给按编号读的入口。
_THREAD_LIST_RECORD_BYTES = 1024 * 1024  # measured: 原来写在读口里的同一个数，第一次建名单时也用它


def _is_busy_or_locked_error(exc: BaseException) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        if sqlite_error_details(exc).get("category") in {"busy", "locked"}:
            return True
        msg = str(exc).lower()
        return "database is locked" in msg or "database table is locked" in msg
    return False


def _workspace(value):
    if not value:
        return ""
    return str(_resolve_root_path(Path(value).expanduser(), strict=False))


# 函数用途: 名单计数和最终展示共用相同的归属与内部会话判定。
def public_thread(metadata, recorded_home, owner_home):
    if isinstance(metadata, dict) and str(metadata.get("thread_kind") or "").strip() == "agent":
        return False
    recorded = str(recorded_home or "").strip()
    return not recorded or not owner_home or recorded == owner_home or os.path.realpath(recorded) == os.path.realpath(owner_home)


# 函数用途: 同一活动时间沿旧目录的正序，跨时间倒序。等时组也按索引分批读，不让同分行撑大排序。
def _activity_rows(threads, conn, scope):
    source, args = ((" FROM threadlist_entries WHERE conv_scope=? AND ", (scope,)) if scope is not None
                    else (" FROM entries WHERE ", ()))
    top = "SELECT sort_at,path" + source
    order = " ORDER BY sort_at DESC,path DESC LIMIT 1"
    head = conn.execute(top + "1" + order, args).fetchone()
    # 库里排首位的会话再次发言，索引时间允许滞后。先核这一条，避免旧时间同分时被截到下一页。
    first = head[1] if head is not None and scope is not None else None
    if first is not None and first.endswith(".json") and is_opaque_id(first[:-5], kind="thread_id"):
        leading = threads.load_report(first[:-5])
        advanced = leading[0] is not None and leading[0].updated_at > head[0]
        if advanced:
            yield first[:-5], *leading
    while head is not None:
        stamp = head[0]
        cursor = conn.execute("SELECT path" + source + "sort_at=? ORDER BY path", (*args, stamp))
        while paths := cursor.fetchmany(_REBUILD_BATCH):
            for (name,) in paths:
                if not name.endswith(".json") or not is_opaque_id(name[:-5], kind="thread_id"):
                    continue
                if name != first:
                    yield name[:-5], *threads.load_report(name[:-5])
                elif not advanced:
                    yield name[:-5], *leading
        head = conn.execute(top + "sort_at<?" + order, (*args, stamp)).fetchone()


class ThreadReadIndex(SessionListIndex):
    """复用列表投影的私有数据库、目录续点和写后发布，不另存线程正文。"""

    # 线程写者原子替换后只发布单条记录，目录戳随每次写入变化；持续改写时从头重扫永远走不完。
    _continues_pass = True

    def __init__(self, threads, *, resolved_root: Path | None = None):
        self.threads = threads
        self._uncached_refresh = False
        super().__init__(
            threads.storage.threads_dir,
            kind="thread",
            reader=self._read,
            resolved_root=resolved_root,
        )

    def _oversize(self, path):
        try:
            size = _source_size(path)
        except FileNotFoundError:
            return None
        if size > _THREAD_LIST_RECORD_BYTES:
            return {"error_code": "THREAD_INDEX_RECORD_TOO_LARGE", "thread_id": path.stem,
                    "context": "conversation.thread.list", "side_effects": "not_started",
                    "message": "线程元数据超过列表单条1MiB读取预算；请用准确thread_id检查记录，列表不会读取超预算正文。"}
        return None

    def _read(self, path):
        from ..common.opaque_id import validate_opaque_id
        from .store_threads import _clone_cached_thread

        try:
            validate_opaque_id(path.stem, kind="thread_id")
        except ValueError:
            return {}, None
        error = self._oversize(path)
        if error:
            return {}, error
        thread, error = self.threads._load_path_report(
            path, clone=False, use_cache=not self._uncached_refresh
        )
        if error or thread is None:
            return {}, error
        payload = (thread if self._uncached_refresh else _clone_cached_thread(thread)).to_dict()
        payload["workspace_root"] = _workspace(thread.workspace_root)
        return payload, None

    def _filter_field(self):
        return "workspace_root"

    # 函数用途: 同名次改归属时 revision 可以不变，目录水位也须纳入证明。
    def _work_source(self, conn):
        keys = ("page_epoch", "generation", "revision", "directory")
        values = self._page_meta_values(conn, keys, runtime=True)
        return json.dumps(values, sort_keys=True)

    # 函数用途: 旧写者只推进主名单，旧布尔标记或不同版的计数一律不能作答。
    def _work_current(self, conn):
        ready = self._rt_meta(conn, "work_ready")
        return bool(ready) and ready == self._work_source(conn)

    # 函数用途: 一条会话在工作目录里算哪一类；不算在内的是空。单步配额读不完的另记一笔，交给后台完整读口，核实前不计入任何一类。
    def _work_state(self, thread, error):
        if error:
            return "check" if error.get("error_code") == "THREAD_INDEX_RECORD_TOO_LARGE" else "unreadable"
        shown = thread and public_thread(thread.get("metadata"), thread.get("owner_home"), str(self._rt_info.owner_root))
        return "visible" if shown else ""

    # LLM: 名单刚清空，一行旧的都没有；几万条会话逐条先查再写，光这一步就二十多秒。所以一叠一起写，两个总数最后写一次。
    # 函数用途: 第一次建名单时，把看好的会话连同它在工作目录里的那一笔成批写进去；写出来的和逐条写的一样。
    def _rt_fill(self, conn, generation, looked):
        target, totals = self._rt_info, Counter()
        for pile in batched(looked, _REBUILD_BATCH):
            rows, marks = [], []
            for path, (version, payload, error) in pile:
                if version == "missing":
                    continue
                relative = str(path.relative_to(self.root))
                rows.append((target.conv_scope, relative, *self._rt_place(payload, error), version, generation))
                state = self._work_state(payload, error)
                if state == "check":
                    marks.append((target.index_kind, target.conv_scope, "check:" + path.stem, "1"))
                elif state:
                    marks.append((target.index_kind, target.conv_scope, "work:" + path.stem, state))
                    totals[state] += 1
            conn.executemany(f"INSERT INTO {target.item_table}(conv_scope, path, sort_at, filter_key, stamp, generation) "
                             "VALUES (?,?,?,?,?,?)", rows)
            conn.executemany("INSERT OR REPLACE INTO conv_list_meta(index_kind, conv_scope, key, value) VALUES (?,?,?,?)", marks)
        for state, count in totals.items():
            self._rt_put_meta(conn, "work_" + state, count)

    # LLM: 名单只要活动时间、归属和内部标记；逐条读要为每条会话查三次库，再复制出一份完整的对象。
    #   本回合里还没写进库的展示、超大的、读不懂的、库里没有的，都交回原来的读法，结果和报的错与原来一样。
    # 函数用途: 第一次建名单时一次看一叠会话，一条查询取回这一叠。
    def _rt_look_pile(self, paths):
        rows = kept_files.read_together(paths)
        return [self._place_from(path, rows.get(path)) or self._rt_look(path) for path in paths]

    def _place_from(self, path, row):
        from .models import ConversationThread
        from .store_threads import has_thread_overlay

        if row is None or len(row[0]) > _THREAD_LIST_RECORD_BYTES or has_thread_overlay(path):
            return None
        body, stat = row
        try:
            payload = json.loads(body)
            thread = ConversationThread.from_dict(payload) if isinstance(payload, dict) else None
        except (ValueError, KeyError, TypeError):  # keep: 读不懂的交回原来的读法，由它给出准确的错误
            return None
        if thread is None or thread.thread_id != path.stem or not is_opaque_id(path.stem, kind="thread_id"):
            return None
        return _kept_version(stat.st_size, stat.st_mtime_ns, stat.revision), {
            "updated_at": thread.updated_at, "workspace_root": _workspace(thread.workspace_root),
            "metadata": thread.metadata, "owner_home": thread.owner_home,
        }, None

    # 函数用途: 复用名单元数据的有序主键，补工作目录独有的编号顺序和可见总数。只在成员变化时改计数。
    def _work_member(self, conn, path, thread, error):
        target = self._rt_info
        key = "work:" + path.stem
        state = self._work_state(thread, error)
        if state == "check":
            self._rt_put_meta(conn, "check:" + path.stem, 1)
            state = ""
        before = self._rt_meta(conn, key)
        if before == state:
            return
        if state:
            self._rt_put_meta(conn, key, state)
        else:
            conn.execute("DELETE FROM conv_list_meta WHERE index_kind='threadlist' AND conv_scope=? AND key=?",
                         (target.conv_scope, key))
        for kind in ("visible", "unreadable"):
            delta = int(state == kind) - int(before == kind)
            if delta:
                counter = "work_" + kind
                self._rt_put_meta(conn, counter, int(self._rt_meta(conn, counter, "0")) + delta)

    # 函数用途: 接管或修复名单时，直接用本次已核对的规范记录登记工作目录。
    def _rt_record(self, conn, path, generation, seen=None):
        version, payload, error = seen or self._rt_look(path)
        super()._rt_record(conn, path, generation, (version, payload, error))
        if version != "missing":
            self._work_member(conn, path, payload, error)

    # 函数用途: 接管与完成标记在同一事务，接管前的名单由后台按页补齐。
    def _adopt_older_list(self, conn, first, older):
        super()._adopt_older_list(conn, first, older)
        if first:
            self._rt_put_meta(conn, "work_ready", self._work_source(conn))

    # 函数用途: 删除和后台剔除过期条目同时撤销工作目录成员。
    def _rt_delete_entry_row(self, conn, relative):
        deleted = super()._rt_delete_entry_row(conn, relative)
        if deleted:
            self._work_member(conn, self.root / relative, None, None)
        return deleted

    # 函数用途: 名单发布时直接复用它读到的记录；只给本次发布绑定读者，不改其它线程共用的实例。
    def _rt_publish(self, path, *, source_before=None, wait_ms=None):
        from ..user_space import kept_files

        # 函数用途: 即使仍排第一，归属和内部身份也须随原名单的同一事务更新。
        def read_for_publish(source):
            payload, error = self.reader(source)
            if source == path:
                self._work_member(conn, source, payload, error)
            return payload, error

        publishing = copy(self)
        publishing.reader = read_for_publish
        with kept_files.transaction(self._rt_info.owner_root, scope="user", durable=False, wait_ms=wait_ms) as conn:
            before = self._work_source(conn)
            SessionListIndex._rt_publish(publishing, path, source_before=source_before, wait_ms=wait_ms)
            # 新写者只能为自己同时更新的成员续签，不能替中间的旧写者确认完整。
            for mark in ("work_ready", "work_build"):
                if before and self._rt_meta(conn, mark) == before:
                    self._rt_put_meta(conn, mark, self._work_source(conn))

    # 函数用途: 旧写者可能已从主名单删行，用工作目录自己的主键逐页撤掉孤立成员。
    def _prune_work(self, conn, after, budget):
        if after == "work;":
            return True
        rows = conn.execute(
            "SELECT m.key,t.path FROM conv_list_meta m LEFT JOIN threadlist_entries t "
            "ON t.conv_scope=m.conv_scope AND t.path=substr(m.key,6)||'.json' "
            "WHERE m.index_kind='threadlist' AND m.conv_scope=? AND m.key>? AND m.key<'work;' "
            "ORDER BY m.key LIMIT ?", (self._rt_info.conv_scope, after, _REBUILD_BATCH),
        ).fetchall()
        for key, path in rows:
            if budget is not None and budget.exhausted():
                break
            if budget is not None:
                budget.charge(entries=1)
            if path is None:
                self._work_member(conn, self.root / (key[5:] + ".json"), None, None)
            after = key
        else:
            if len(rows) < _REBUILD_BATCH:
                after = "work;"
        self._rt_put_meta(conn, "work_prune", after)
        return after == "work;"

    # 函数用途: 超额项有自己的主键范围，普通发布不必重扫所有会话。
    def _pending_checks(self, conn, limit):
        return conn.execute(
            "SELECT key FROM conv_list_meta WHERE index_kind='threadlist' AND conv_scope=? "
            "AND key>'check:' AND key<'check;' ORDER BY key LIMIT ?",
            (self._rt_info.conv_scope, limit),
        ).fetchall()

    # 函数用途: 用完整读者区分真坏件和大会话，同事务补准活动顺序、归属与计数。
    def _check_deferred(self, conn, budget):
        pending = self._pending_checks(conn, _REBUILD_BATCH)
        if not pending:
            return True
        generation = int(self._rt_meta(conn, "generation"))
        changed = False
        for (key,) in pending:
            if budget is not None and budget.exhausted():
                break
            name = key[6:]
            if budget is not None:
                budget.charge(entries=1)
            if is_opaque_id(name, kind="thread_id"):
                path = self.root / (name + ".json")
                version = _stamp(path)
                if version != "missing":
                    if budget is not None:
                        budget.charge(size=_source_size(path))
                    thread, error = self.threads._load_path_report(path, clone=False, use_cache=False)
                    payload = thread.to_dict() if thread else {}
                    if thread:
                        payload["workspace_root"] = _workspace(thread.workspace_root)
                    self._rt_record(conn, path, generation, (version, payload, error))
                    changed = True
            conn.execute("DELETE FROM conv_list_meta WHERE index_kind='threadlist' AND conv_scope=? AND key=?",
                         (self._rt_info.conv_scope, key))
        if changed:
            self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision")) + 1)
            self._rt_put_meta(conn, "work_ready", self._work_source(conn))
        return not self._pending_checks(conn, 1)

    # 函数用途: 旧名单未记录可见条数，沿原维护配额按文件名续建；并发发布单独更新自己的成员。
    def _backfill_work(self, conn, budget):
        source = self._work_source(conn)
        build = self._rt_meta(conn, "work_build")
        after = self._rt_meta(conn, "work_after") if build else ""
        prune = self._rt_meta(conn, "work_prune") if build else "work:"
        if not build:
            build = source
            self._rt_put_meta(conn, "work_build", build)
        pruned = self._prune_work(conn, prune, budget)
        rows = conn.execute(
            "SELECT path,sort_at FROM threadlist_entries WHERE conv_scope=? AND path>? ORDER BY path LIMIT ?",
            (self._rt_info.conv_scope, after, _REBUILD_BATCH),
        ).fetchall()
        for name, sort_at in rows:
            if budget is not None and budget.exhausted():
                break
            after = name
            if budget is not None:
                budget.charge(entries=1)
            if name.endswith(".json") and is_opaque_id(name[:-5], kind="thread_id"):
                path = self.root / name
                if budget is not None:
                    budget.charge(size=_source_size(path))
                thread, error = self.threads._load_path_report(path, clone=False, use_cache=False)
                self._work_member(conn, path, thread.to_dict() if thread else None, error)
                # 不认识待核标记的旧写者会把超额项的活动时间写成零。
                if sort_at == 0 and thread and thread.updated_at and self._oversize(path):
                    self._rt_put_meta(conn, "check:" + path.stem, 1)
        else:
            if len(rows) < _REBUILD_BATCH and pruned:
                self._rt_put_meta(conn, "work_build", "")
                self._rt_put_meta(conn, "work_after", "")
                # 旧写者可能改过已经走过的前缀。本轮走完再核对，期间仍由原读口作答。
                if build == source:
                    self._rt_put_meta(conn, "work_ready", source)
                    return True
                return False
        self._rt_put_meta(conn, "work_after", after)
        return False

    # 函数用途: 用量候选按原来全量名单的时间、文件名正序排，坏账数独立于窗口和观察记录。
    def audit_candidates(self, candidates):
        with self._tool_snapshot() as source:
            if source is None:
                rows, errors = self.threads.list_report(limit=0)
                return [row.thread_id for row in rows if row.thread_id in candidates], len(errors), bool(rows)
            conn, scope = source
            selected = []
            for name in candidates:
                if is_opaque_id(name, kind="thread_id"):
                    thread, error = self.threads.load_report(name)
                    if thread is not None and not error:
                        selected.append((thread.updated_at, name + ".json", name))
            if scope is not None:
                unreadable = int(self._rt_meta(conn, "work_unreadable", "0"))
                available = bool(selected) or int(self._rt_meta(conn, "work_visible", "0")) > 0
            else:
                # 旧库的坏件和超额项都记在时间零，快照已经排除了这类库。
                unreadable = 0
                available = bool(selected)
            if not available:
                available = any(row is not None for _, row, error in _activity_rows(self.threads, conn, scope))
            return [name for _, _, name in sorted(selected)], unreadable, available

    # 函数用途: 工作分块最终按公开编号而非文件名排序；用上页末编号定位，同一快照核对原会话。
    def work_page(self, *, owner_home, after, limit, item, include):
        with self._tool_snapshot() as source:
            if source is None or source[1] is None or owner_home != os.path.realpath(self._rt_info.owner_root):
                return None
            conn, scope = source
            size = int(self._rt_meta(conn, "work_visible", "0"))
            errors = int(self._rt_meta(conn, "work_unreadable", "0"))
            version = (self._rt_meta(conn, "page_epoch"), self._rt_meta(conn, "directory"),
                       self._rt_meta(conn, "revision"), size, errors)
            ref = resolve_kept_dir_ref(self.root)
            lower = ""
            if after:
                bound = conn.execute("SELECT key FROM kept_files WHERE rowid=? AND family=?",
                                     (after, ref.family.name)).fetchone()
                if bound is not None and bound[0].startswith(ref.key_prefix):
                    lower = bound[0][len(ref.key_prefix):-5]
            if item:
                names = [item[7:]] if item.startswith("thread:") and is_opaque_id(item[7:], kind="thread_id") else []
            else:
                names = [key[5:] for (key,) in conn.execute(
                    "SELECT key FROM conv_list_meta WHERE index_kind='threadlist' AND conv_scope=? "
                    "AND key>? AND key<'work;' AND value='visible' ORDER BY key LIMIT ?",
                    (scope, "work:" + lower, limit),
                )]
            result, positions = [], {}
            for name in names:
                if not is_opaque_id(name, kind="thread_id"):
                    return None
                thread, error = self.threads.load_report(name)
                if thread is not None and include(thread):
                    result.append(thread)
                    if not item:
                        positions[name] = conn.execute("SELECT rowid FROM kept_files WHERE family=? AND key=?",
                                                       (ref.family.name, ref.key_prefix + name + ".json")).fetchone()[0]
                elif not item:
                    return None
            return result, size, errors, version, lower, positions

    # 函数用途: 名单和会话共用一个只读快照。旧库未接手或投影没追上时，不能拿半张名单报完整结果。
    @contextmanager
    def _tool_snapshot(self):
        from ..user_space import kept_files

        target = self._rt_info
        # 在检查任何标记前就进入只读域，连旧名单和原记录的读取也不能触发接管。
        with ExitStack() as stack:
            if target is not None:
                conn = stack.enter_context(kept_files.readonly_snapshot(target.owner_root))
                if conn is not None and kept_files._query_family_enabled_in_db(conn, target.marker_family, "user"):
                    if (self._rt_meta(conn, "complete") == "1"
                            and self._rt_meta(conn, "directory") == self._rt_kept_dir_stamp(conn)
                            and self._work_current(conn) and not self._pending_checks(conn, 1)):
                        yield conn, target.conv_scope
                    else:
                        yield None
                    return
            with self._connection(read_only=True) as conn:
                if conn is not None:
                    ready, changed = self._readonly_index_ready(conn)
                    if changed:
                        _record_probe_repair_hints(self.path, changed)
                    # 旧独立库没有待核标记，零时间行可能是超额的最新会话。
                    if ready and conn.execute("SELECT 1 FROM entries WHERE sort_at=0 LIMIT 1").fetchone() is None:
                        yield conn, None
                        return
            yield None

    # 函数用途: 按索引取候选，仍从规范记录核对归属、内部会话和继任发表，凑足可见条数即停。
    def visible_report(self, *, limit, include):
        with self._tool_snapshot() as source:
            if source is None:
                rows, errors = self.threads.list_report(limit=0)
                rows.sort(key=lambda row: row.updated_at, reverse=True)
                return [row for row in rows if include(row)][:limit], len(errors)
            conn, scope = source
            indexed = scope is not None
            unreadable = int(self._rt_meta(conn, "work_unreadable", "0")) if indexed else 0
            result = []
            for name, thread, error in _activity_rows(self.threads, conn, scope):
                if error and (not indexed or self._rt_meta(conn, "work:" + name) != "unreadable"):
                    unreadable += 1
                if thread is not None and include(thread):
                    result.append(thread)
                    if len(result) == limit:
                        break
            return result, unreadable

    @staticmethod
    def _partial_error() -> dict[str, object]:
        return {
            "error_code": "THREAD_INDEX_PARTIAL",
            "context": "conversation.thread.list",
            "side_effects": "projection_only",
            "retryable": True,
            "message": "线程读索引尚未追平；使用线程索引后台维护继续回填，完整导出显式调用limit=0。",
        }

    # 函数用途: 按名单读出会话；whole 为假，或者有会话在取名单之后被删掉、挪走，都注明名单不完整。
    def _load_candidate_rows(self, candidate_rows, *, key: str | None, whole: bool = True):
        from .store_threads import _clone_cached_thread

        result, errors = [], []
        for row in candidate_rows:
            path = self.root / row["path"]
            error = self._oversize(path)
            thread = None
            if error is None:
                thread, error = self.threads._load_path_report(path, clone=False)
            if error:
                errors.append(error)
            elif thread is not None and (key is None or _workspace(thread.workspace_root) == key):
                result.append(_clone_cached_thread(thread))
            else:
                whole = False
        if not whole:
            errors.append(self._partial_error())
        result.sort(key=lambda item: (item.updated_at, item.thread_id))
        return result, errors

    def report(self, *, limit, workspace_dir=None):
        """一次最多回填128目录项和读取limit个候选；优先走无锁只读快路，未追平显式返回partial。"""
        from ..user_space import kept_files
        from .store_threads import _clone_cached_thread

        key = _workspace(workspace_dir) if workspace_dir is not None else None
        if self._rt_active():
            t = self._rt_info
            assert t is not None
            where, args = ("", ()) if key is None else (" AND filter_key=?", (key,))
            fast_candidates = None
            fallback_candidates = None
            initialized = False
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn, one_read_snapshot(ro_conn):
                meta_dir = self._rt_meta(ro_conn, "directory")
                initialized = bool(meta_dir) and "_refresh" not in self.__dict__
                ready = (
                    initialized
                    and self._rt_meta(ro_conn, "complete") == "1"
                    and meta_dir == self._rt_kept_dir_stamp(ro_conn)
                )
                rows = ro_conn.execute(
                    "SELECT path, stamp, sort_at, filter_key FROM threadlist_entries "
                    "WHERE conv_scope=?" + where + " ORDER BY sort_at DESC, path DESC LIMIT ?",
                    (t.conv_scope, *args, limit),
                ).fetchall()
                if ready:
                    fast_candidates = rows
                else:
                    fallback_candidates = rows
            if fast_candidates is not None:
                return self._load_candidate_rows(fast_candidates, key=key)
            if initialized:
                return self._load_candidate_rows(fallback_candidates or (), key=key, whole=False)
            try:
                with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                    complete = self._rt_refresh(conn)
                    candidates = conn.execute(
                        "SELECT path, stamp FROM threadlist_entries "
                        "WHERE conv_scope=?" + where + " ORDER BY sort_at DESC, path DESC LIMIT ?",
                        (t.conv_scope, *args, limit),
                    ).fetchall()
                    result, errors = [], []
                    changed = False
                    for row in candidates:
                        path = self.root / row["path"]
                        if _stamp(path) != row["stamp"]:
                            self._rt_record(conn, path, int(self._rt_meta(conn, "generation", "1")))
                            complete = False
                            changed = True
                        error = self._oversize(path)
                        thread = None
                        if error is None:
                            thread, error = self.threads._load_path_report(path, clone=False)
                        if error:
                            errors.append(error)
                        elif thread is not None and (key is None or _workspace(thread.workspace_root) == key):
                            result.append(_clone_cached_thread(thread))
                    if changed:
                        self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
                    if not complete:
                        errors.append(self._partial_error())
                    result.sort(key=lambda item: (item.updated_at, item.thread_id))
                    return result, errors
            except (BlockingIOError, sqlite3.OperationalError) as exc:
                if not _is_busy_or_locked_error(exc):
                    raise
                result, errors = self._load_candidate_rows(fallback_candidates or (), key=key)
                errors.append(self._partial_error())
                return result, errors

        probed_changes: list[str] = []
        fast_candidates = None
        fallback_candidates = None
        initialized = False
        where, args = ("", ()) if key is None else (" WHERE filter_key=?", (key,))
        with self._connection(read_only=True) as conn:
            if conn is not None:
                try:
                    initialized = bool(self._meta(conn, "directory"))
                    if "_refresh" in self.__dict__ or "_probe_file_identities" in self.__dict__:
                        initialized = False
                    ready, probed_changes = self._readonly_index_ready(conn)
                    rows = conn.execute(
                        "SELECT path,stamp,sort_at,filter_key FROM entries"
                        + where
                        + " ORDER BY sort_at DESC,path DESC LIMIT ?",
                        (*args, limit),
                    ).fetchall()
                    if ready:
                        fast_candidates = rows
                    else:
                        fallback_candidates = rows
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise
                    initialized = False
                    fast_candidates = None
                    fallback_candidates = None

        if fast_candidates is not None:
            mismatched = [
                row["path"]
                for row in fast_candidates
                if not self._fast_row_still_matches_source(row, self.root / row["path"])
            ]
            if not mismatched:
                return self._load_candidate_rows(fast_candidates, key=key)
            _record_probe_repair_hints(self.path, mismatched)
            result, errors = self._load_candidate_rows(fast_candidates, key=key)
            errors.append(self._partial_error())
            return result, errors

        if initialized:
            if probed_changes:
                _record_probe_repair_hints(self.path, probed_changes)
            result, errors = self._load_candidate_rows(fallback_candidates or (), key=key)
            errors.append(self._partial_error())
            return result, errors

        try:
            with self._connection(blocking=False) as conn:
                complete = self._refresh(conn)
                if self._sync_probed_changes(conn, probed_changes):
                    complete = False
                candidates = conn.execute(
                    "SELECT path,stamp FROM entries"
                    + where
                    + " ORDER BY sort_at DESC,path DESC LIMIT ?",
                    (*args, limit),
                ).fetchall()
                result, errors = [], []
                changed = False
                for row in candidates:
                    path = self.root / row["path"]
                    if _stamp(path) != row["stamp"]:
                        if not conn.in_transaction:
                            conn.execute("BEGIN IMMEDIATE")
                        self._record(conn, path, int(self._meta(conn, "generation", "0")))
                        complete = False
                        changed = True
                    error = self._oversize(path)
                    thread = None
                    if error is None:
                        thread, error = self.threads._load_path_report(path, clone=False)
                    if error:
                        errors.append(error)
                    elif thread is not None and (key is None or _workspace(thread.workspace_root) == key):
                        result.append(_clone_cached_thread(thread))
                if changed:
                    self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
                if not complete:
                    errors.append(self._partial_error())
                result.sort(key=lambda item: (item.updated_at, item.thread_id))
                return result, errors
        except (BlockingIOError, sqlite3.OperationalError) as exc:
            if not _is_busy_or_locked_error(exc):
                raise
            result, errors = self._load_candidate_rows(fallback_candidates or (), key=key)
            errors.append(self._partial_error())
            return result, errors

    def maintain(self, *, budget=None):
        """后台每轮只推进现有目录页；调用者负责调度抖动和轮次预算。"""
        if budget is not None and budget.exhausted():
            return {"coverage": "partial", "side_effects": "not_started"}
        if self._rt_active():
            from ..user_space import kept_files

            t = self._rt_info
            assert t is not None
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn:
                if (
                    self._rt_meta(ro_conn, "complete") == "1"
                    and self._rt_meta(ro_conn, "directory") == self._rt_kept_dir_stamp(ro_conn)
                    and self._work_current(ro_conn)
                    and not self._pending_checks(ro_conn, 1)
                ):
                    return {"coverage": "complete", "side_effects": "projection_only"}
            with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                passes = self._rt_meta(conn, "passes_completed", "0")
                self._uncached_refresh = True
                try:
                    complete = self._rt_refresh(conn, budget=budget)
                    if complete and not self._work_current(conn):
                        complete = self._backfill_work(conn, budget)
                    if complete:
                        complete = self._check_deferred(conn, budget)
                finally:
                    self._uncached_refresh = False
                ended = self._rt_meta(conn, "passes_completed", "0") != passes
            outcome = {"coverage": "complete" if complete else "partial", "side_effects": "projection_only"}
            if ended:
                outcome["pass_complete"] = True
            return outcome
        with self._connection(blocking=budget is None) as conn:
            passes = self._meta(conn, "passes_completed", "0")
            self._uncached_refresh = True
            try:
                complete = self._refresh(conn, budget=budget)
            finally:
                self._uncached_refresh = False
            ended = self._meta(conn, "passes_completed", "0") != passes
        outcome = {"coverage": "complete" if complete else "partial", "side_effects": "projection_only"}
        if ended:
            # 目录在途中变过，覆盖仍是 partial；但这一轮已走完，通道可以换下一个根，下一轮从新游标开始。
            outcome["pass_complete"] = True
        return outcome


def publish_thread(threads, path, *, source_before=None):
    """写后重读canonical；投影失败不把已成功业务写入伪装成未执行。"""
    from ..concurrency.creation_scope import defer_until_creation_guards_exit

    # 传路径，创建回滚或并发推进时同样以锁外重新读取的规范线程为准。
    if not defer_until_creation_guards_exit(lambda _: _publish_current_thread(threads, path)):
        _publish_current_thread(threads, path, source_before=source_before)


def _publish_current_thread(threads, path, *, source_before=None):
    import logging
    import sqlite3

    from .store_threads import ThreadStore

    index = threads._get_read_index() if isinstance(threads, ThreadStore) else ThreadReadIndex(threads)
    try:
        index.publish(path, source_before=source_before)
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        logging.getLogger(__name__).warning("THREAD_INDEX_PUBLISH_FAILED canonical_committed=true type=%s reason=%s",
                                           type(exc).__name__, str(exc))
        try:
            index.mark_publish_dirty()
        except OSError:  # keep: 规范线程已落盘，脏标记补写失败由后台列表维护轮询兜底
            pass


class _LaneBudget:
    """把原不可变通道配额映射为本次累计计量，截止时间保持调用者原值。"""

    def __init__(self, original):
        self.original = original
        self.max_entries = original.max_items if original.max_items is not None else 128
        self.entries = self.size = 0

    def charge(self, *, entries=0, size=0):
        self.entries += entries
        self.size += size

    def exhausted(self):
        return self.original.exhausted(self.entries, self.size)


def _skip_refused_root(state, root, budget, exc):
    """保留工作区发现续点，下一完整轮次再核验本根。"""
    state.pop("root", None)
    return {
        "cursor": state, "complete": False, "items": budget.entries, "bytes": budget.size,
        "errors": [{
            "code": "THREAD_INDEX_MAINTENANCE_DEFERRED", "disposition": "root_skipped",
            "root": root, "error_type": type(exc).__name__, "message": str(exc),
            "side_effects": "projection_only",
            "next_action": "沿当前游标维护其余根。检查该根和投影路径中的符号链接、文件类型或身份变化。下一轮完整扫描会重新核验。",
        }],
    }


def maintain_thread_index_lane(request):
    """每轮推进一个canonical会话根；工作区发现也使用同一共享预算和续点。"""
    import sqlite3

    from ..user_space.directory_paging import directory_page
    from .store_layout import ConversationStorage
    from .store_threads import ThreadStore

    state = dict(request.cursor)
    errors = []
    budget = _LaneBudget(request.budget)

    def receipt(*, complete=False):
        outcome = {
            "cursor": {} if complete else state, "complete": complete,
            "items": budget.entries, "bytes": budget.size,
        }
        if errors:
            outcome["errors"] = errors
        return outcome

    def defer(exc, *, side_effects):
        errors.append({
            "code": "THREAD_INDEX_MAINTENANCE_DEFERRED", "error_type": type(exc).__name__,
            "message": str(exc), "side_effects": side_effects,
            "next_action": "保留游标，下一维护片重试；不修改canonical线程。",
        })
        return receipt()

    def skip_refused(root, exc):
        outcome = _skip_refused_root(state, root, budget, exc)
        return {**outcome, "errors": [*errors, *outcome["errors"]]}

    if budget.exhausted():
        return {"cursor": state, "complete": False, "items": 0, "bytes": 0}
    owner = Path(request.home.owner_home_dir)
    root = state.get("root")
    if root is None and not state.get("direct_done"):
        root = "conversations"
        state["direct_done"] = True
    configured = getattr(getattr(request, "config", None), "conversation_workspace", "")
    if root is None and configured and not state.get("configured_done"):
        state["configured_done"] = True
        try:
            relative = Path(configured).expanduser().absolute().relative_to(owner.absolute())
        except ValueError:
            relative = None
        if relative is None or ".." in relative.parts:
            # 在任何目录探测之前拒绝越界配置；当前片仍可发现本 owner 的规范工作区。
            errors.append({
                "code": "THREAD_INDEX_CONFIG_SCOPE_MISMATCH",
                "message": "conversation_workspace不在当前owner目录内。",
                "side_effects": "not_started",
                "next_action": "将 conversation_workspace 改为当前 owner 目录内的规范路径，下一完整轮次重新核验。",
            })
        else:
            root = str(relative)
    if root is None:
        workspace = Path(request.home.owner_workspace_dir).relative_to(owner)
        parts = (*workspace.parts, "runtime", "workspaces")
        names, cursor, done = directory_page(owner, parts, state.get("scopes", {}), 1,
                                             require_dir_fd=False)
        state["scopes"] = cursor
        budget.charge(entries=len(names))
        if names:
            root = str(Path(*parts, names[0], "conversations"))
        elif done:
            return receipt(complete=True)
    if root is not None and not budget.exhausted():
        # 相对路径来源只有本模块的规范发现器；恢复游标不授予越界或链接目录读取权。
        import os

        from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
        from ..user_space import kept_files
        state["root"] = root
        has_kept_threads = kept_files.active_dir(owner / root / "threads") is not None
        descriptor = None
        try:
            descriptor = open_directory_beneath(owner, Path(root).parts, require_dir_fd=False)
        except (FileNotFoundError, NotADirectoryError):
            if not has_kept_threads:
                state.pop("root", None)
        except NoFollowPathError as exc:
            return skip_refused(root, exc)
        except OSError as exc:
            return defer(exc, side_effects="not_started")
        if descriptor is not None or has_kept_threads:
            if descriptor is not None:
                os.close(descriptor)
            threads = ThreadStore(ConversationStorage(owner / root, initialize=False))
            try:
                outcome = request.run_write(lambda: ThreadReadIndex(threads).maintain(budget=budget))
            except NoFollowPathError as exc:
                return skip_refused(root, exc)
            except (OSError, ValueError, sqlite3.Error) as exc:
                return defer(exc, side_effects="projection_only")
            if outcome["coverage"] == "complete" or outcome.get("pass_complete"):
                state.pop("root", None)
    elif root is not None:
        state["root"] = root
    return receipt()


def scheduled_thread_terminal_proof(home, thread, cutoff, *, max_bytes=1048576, deadline=None, scan_budget=None):
    """准确原调度历史行只证明终态；引用、活跃claim/wake及正式历史仍归原留存门。"""
    from types import SimpleNamespace

    from ..scheduler.history_index import SchedulerHistoryIndex
    from ..scheduler.repository import _SchedulerRecordParsing

    run_id = thread.metadata.get("scheduler_run_id")
    unknown = {"status": "unknown", "reason": "SCHEDULER_THREAD_IDENTITY_INVALID", "side_effects": "not_started",
               "bytes_read": 0, "byte_scope": "canonical_source"}
    if (thread.metadata.get("thread_kind") != "scheduled" or not isinstance(run_id, str)
            or thread.thread_id != "thread-" + run_id or thread.owner_id != home.owner_id
            or thread.owner_home != str(home.owner_home_dir) or thread.channel_bindings or thread.active_task_ids):
        return unknown
    owner = {"provider": home.owner_provider, "kind": home.owner_kind, "id": home.owner_id}
    context = SimpleNamespace(owner=owner)
    def parse(payload, *, terminal=False):
        return _SchedulerRecordParsing._parse_run(context, payload, terminal=terminal)
    history = Path(home.owner_scheduler_history_jsonl)
    try:
        history.relative_to(Path(home.owner_home_dir))
    except ValueError:
        return unknown
    index = SchedulerHistoryIndex(history, owner, parse, read_only=True)
    proof = index.terminal_run_proof(run_id, thread_id=thread.thread_id, cutoff=cutoff, max_bytes=max_bytes, deadline=deadline,
                                     scan_budget=scan_budget)
    if proof.get("status") == "settled" and proof.get("execution_mode") != "isolated":
        return {**proof, "status": "unknown", "reason": "SCHEDULER_THREAD_EXECUTION_NOT_ISOLATED"}
    return proof
