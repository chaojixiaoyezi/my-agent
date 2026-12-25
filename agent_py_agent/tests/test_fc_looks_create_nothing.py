"""看一眼一个不存在的人，不建他的文件夹；接收老用户的旧文件，每份只读一遍。"""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections
from agent_py_agent.agent.runtime_errors import runtime_error_report
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES


def _person(tmp_path: Path, name: str = "alice") -> Path:
    return tmp_path / "home" / "owners" / "local" / name


def _tasks_folder(person: Path) -> Path:
    return person / "workspace" / "runtime" / "workspaces" / "w" / "conversations"


def _task_path(person: Path, name: str) -> Path:
    return _tasks_folder(person) / "session_tasks" / f"{name}.json"


def test_looking_at_a_person_who_does_not_exist_leaves_nothing(tmp_path):
    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    assert kept_files.active_ref(path) is not None  # 会写的进程里，记录归数据库管
    assert not kept_files.exists(path)
    assert kept_files.read_with_stat(path) is None
    with pytest.raises(FileNotFoundError):
        kept_files.read(path)
    assert list(kept_files.listing(path.parent, "*.json")) == []
    assert not (tmp_path / "home").exists()


def test_the_first_write_creates_the_person_and_everybody_sees_it(tmp_path):
    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    assert not kept_files.exists(path)
    kept_files.write(path, b"{}")
    assert (person / "runtime.db").is_file() and not path.exists()
    assert kept_files.read(path) == b"{}"
    kept_files.close_connections(person)
    with kept_files.writable_process_scope(False):
        assert kept_files.active_ref(path) is not None and kept_files.read(path) == b"{}"


def test_a_removed_person_does_not_come_back_by_a_look(tmp_path):
    import shutil

    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    kept_files.write(path, b"{}")
    kept_files.close_connections(person)
    shutil.rmtree(person)
    assert not kept_files.exists(path)
    assert not person.exists()


def _old_tasks(person: Path, count: int) -> Path:
    folder = _task_path(person, "x").parent
    folder.mkdir(parents=True, mode=0o700)
    for number in range(count):
        task = SessionTask(f"task-{number:04}", "source", "target", "method", status="done", created_at=number + 1)
        (folder / f"{task.task_id}.json").write_text(json.dumps(task.to_dict()))
    return folder


@pytest.mark.parametrize("count", [40, 160])
def test_old_files_are_read_once_each(tmp_path, monkeypatch, count):
    person = _person(tmp_path)
    folder = _old_tasks(person, count)
    listed, read = [], []
    real_scan, real_read = kept_files._scan_family_legacy_files, kept_files.OlderFiles.read

    def scan(root, family):
        if family.name == "user_conv_session_task":
            listed.append(1)
        return real_scan(root, family)

    def one(older, path):
        if path.parent == folder:
            read.append(path.name)
        return real_read(older, path)

    monkeypatch.setattr(kept_files, "_scan_family_legacy_files", scan)
    monkeypatch.setattr(kept_files.OlderFiles, "read", one)
    page = ConversationStore(_tasks_folder(person)).session_tasks.list_page(limit=5)
    assert len(page["items"]) == 5
    assert sorted(read) == sorted(set(read)), "each old file is read once"
    assert len(read) == count
    assert len(listed) <= 4, len(listed)
    assert not list(folder.glob("*.json")) if folder.exists() else True


def test_bodies_are_not_collected_in_memory(tmp_path, monkeypatch):
    """读在前面、还没写进库的只有固定的几叠：旧文件再多，内存里也不会越堆越高。"""
    ahead = (kept_files._OLDER_PILES_AHEAD_COUNT + 2) * kept_files._OLDER_PILE_FILES_COUNT
    person, total = _person(tmp_path), ahead + 200
    _old_tasks(person, total)
    read, stored, waiting = [], [], []
    real_read, real_insert = kept_files.OlderFiles.read, kept_files._insert_older_pile

    def insert(conn, family, pile, older):
        waiting.append(len(read) - len(stored))
        stored.extend(pile)
        return real_insert(conn, family, pile, older)

    monkeypatch.setattr(kept_files.OlderFiles, "read", lambda older, path: read.append(path) or real_read(older, path))
    monkeypatch.setattr(kept_files, "_insert_older_pile", insert)
    kept_files.switch_family(person, FAMILIES["user_ws_conv_session_task"])
    assert len(read) == len(stored) == total
    assert max(waiting) <= ahead


def test_a_rolled_back_take_over_is_not_remembered(tmp_path):
    person = _person(tmp_path)
    folder = _old_tasks(person, 3)
    family, root = next(f for f in FAMILIES.values() if f.name == "user_conv_session_task"), person
    with pytest.raises(RuntimeError), kept_files.transaction(root, scope="user"):
        assert kept_files.exists(folder / "task-0001.json")
        raise RuntimeError("the outer step failed")
    assert not kept_files.is_family_marked(root, family)
    assert sorted(p.name for p in folder.glob("*.json")) == [f"task-{n:04}.json" for n in range(3)]
    assert kept_files.exists(folder / "task-0001.json")


def test_a_bad_source_undoes_only_itself(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("1")
    b.write_text("2")
    older = kept_files.OlderFiles()
    with older.one_source("good"):
        older.note(a)
    before = older._files[a]
    os.utime(a, ns=(1, 1))
    with older.one_source("bad"):
        older.note(a)
        older.note(b)
        raise ValueError("damaged")
    assert older._files == {a: before}
    with older.one_source("outer"):
        older.note(b)
        with older.one_source("inner"):
            older.drop_database(b)
            raise ValueError("damaged")
    assert set(older._files) == {a, b} and not older._databases


# 上次没正常退出时，库旁边还留着 -wal 和 -shm，这时本进程里谁也没开着它。
def _left_behind(path: Path, scope_root: Path) -> None:
    code = ("import os, sys\nfrom pathlib import Path\nfrom agent_py_agent.agent.runtime_db.schema import park_runtime_connections\n"
            "from agent_py_agent.agent.user_space import kept_files\nkept_files.declare_writable_process()\n"
            "with park_runtime_connections():\n    kept_files.write(Path(sys.argv[1]), b'{}')\n    os._exit(0)\n")
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, timeout=60)
    assert any(scope_root.glob("*.db-shm")) or any(scope_root.glob("*.sqlite3-shm"))


@pytest.mark.parametrize("scope", ["user", "gateway"])
def test_a_look_never_makes_a_writer_of_the_same_process_readonly(tmp_path, scope):
    if scope == "user":
        root = _person(tmp_path)
        path = _task_path(root, "task-1")
    else:
        root = tmp_path / "gateway"
        path = gateway_paths_from_root(root).inbox / "ask-1.json"
    _left_behind(path, root)
    with kept_files.readonly_probe_scope(root, scope=scope) as look:
        assert look().execute("SELECT count(*) FROM kept_files").fetchone()[0] >= 1
        with ThreadPoolExecutor(1) as somebody:
            somebody.submit(kept_files.write, path, b'{"n": 1}').result(timeout=30)
    assert kept_files.read(path) == b'{"n": 1}'


def test_a_mark_is_asked_over_the_connection_that_is_already_open(tmp_path, monkeypatch):
    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    with park_runtime_connections():
        kept_files.write(path, b"{}")
        kept_files._ENABLED_FAMILIES.clear()
        opened = []
        real = readonly_sqlite.readonly_sqlite_connection
        monkeypatch.setattr(readonly_sqlite, "readonly_sqlite_connection",
                            lambda *args, **options: opened.append(args) or real(*args, **options))
        assert kept_files.active_ref(path) is not None and kept_files.read(path) == b"{}"
    assert opened == []


# 一个人歇了一会儿之后的第一句话：收话的那条连接正在打开库，终端挂着的通知请求这时来看。
@pytest.mark.parametrize("met", ["busy", "wal-without-shm"])
def test_a_look_that_meets_an_opening_uses_an_ordinary_connection(tmp_path, monkeypatch, met):
    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    kept_files.write(path, b"{}")
    kept_files.close_connections(person)
    tried = []

    def collide(*args, **options):
        tried.append(met)
        if met == "busy":
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
            raise error
        raise readonly_sqlite.projection_read_failure(
            readonly_sqlite._WalCoverageUnavailable(errno.EAGAIN, "no shm"), person / "runtime.db", "not_started")

    monkeypatch.setattr(readonly_sqlite, "readonly_sqlite_connection", collide)
    with kept_files.readonly_probe_scope(person) as look:
        assert look().execute("SELECT count(*) FROM kept_files").fetchone()[0] == 1
        assert kept_files.read(path) == b"{}"
    assert tried == [met]
    kept_files.close_connections(person)
    with kept_files.writable_process_scope(False), pytest.raises((sqlite3.OperationalError, OSError)):
        with kept_files.readonly_probe_scope(person) as look:
            look()


def _write_and_leave(person: Path) -> None:
    """别的连接写一笔就关库：没有人在用时，关库会把日志并进主库。"""
    conn = sqlite3.connect(person / "runtime.db", timeout=5)
    with conn:
        conn.execute("UPDATE kept_files SET mtime_ns=mtime_ns+1")
    conn.close()


# 没人在用的库，看到一半有人写完走了：这一遍作废，重做的那一遍要看得见刚写进去的。
def test_work_that_met_a_writer_is_done_once_more(tmp_path):
    person = _person(tmp_path)
    kept_files.write(_task_path(person, "task-1"), b"{}")
    kept_files.close_connections(person)
    seen = []

    def question():
        with kept_files.readonly_probe_scope(person) as look:
            seen.append(look().execute("SELECT mtime_ns FROM kept_files").fetchone()[0])
            if len(seen) == 1:
                _write_and_leave(person)
        return seen[-1]

    assert kept_files.look(question) == seen[0] + 1
    assert len(seen) == 2
    kept_files.close_connections(person)

    # 从不写库的进程没有平常的连接可换，照实报错
    seen.clear()
    with kept_files.writable_process_scope(False), pytest.raises(readonly_sqlite.ProjectionReadUnavailableError):
        kept_files.look(question)
    assert len(seen) == 1


@pytest.mark.parametrize("error", [
    PermissionError(errno.EACCES, "no"), ValueError("bad"),
    readonly_sqlite.ProjectionReadUnavailableError("no", reason="projection_path_access_denied"),
])
def test_work_that_was_refused_is_not_repeated(error):
    tried = []

    def question():
        tried.append(error)
        raise error

    with pytest.raises(type(error)):
        kept_files.look(question)
    assert len(tried) == 1


def test_work_is_repeated_only_once_also_when_nested():
    busy = readonly_sqlite.ProjectionReadUnavailableError("busy", reason="sqlite_read_busy", retryable=True)
    tried = []

    def question():
        tried.append(1)
        raise busy

    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError):
        kept_files.look(lambda: kept_files.look(question))
    assert len(tried) == 3  # 里层自己重做一遍，外层再整件重做一遍，到此为止
    tried.clear()
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError):
        kept_files.look(question)
    assert len(tried) == 2


# 库正忙着没读成，和会话绑定对不对是两回事：窗口收到前一种会安静地再问，收到后一种会停掉后台进程的显示。
@pytest.mark.parametrize("reason, retryable, told", [
    ("projection_generation_changed", True, ("unavailable", "projection_transient")),
    ("projection_path_unverified", False, ("invalid", "binding_invalid")),
])
def test_a_page_that_could_not_be_read_does_not_deny_the_binding(reason, retryable, told):
    error = readonly_sqlite.ProjectionReadUnavailableError("no", reason=reason, retryable=retryable)
    for given in (error, runtime_error_report(error, context="conversation.bindings.read")):
        kind = http_handlers._gateway_notice_failure_kind(given, "binding_invalid")
        page = http_handlers._empty_gateway_notice_response(0, 0, binding_state="invalid", failure_kind=kind)
        assert (page["binding_state"], page["failure_kind"]) == told
        assert page["ok"] is False


def test_a_look_keeps_a_refusal(tmp_path, monkeypatch):
    person = _person(tmp_path)
    kept_files.write(_task_path(person, "task-1"), b"{}")
    kept_files.close_connections(person)

    def refuse(*args, **options):
        raise readonly_sqlite.projection_read_failure(PermissionError(errno.EACCES, "no"), person / "runtime.db", "not_started")

    monkeypatch.setattr(readonly_sqlite, "readonly_sqlite_connection", refuse)
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError, match="access_denied"):
        with kept_files.readonly_probe_scope(person) as look:
            look()


def test_looks_and_openings_at_the_same_time(tmp_path):
    person = _person(tmp_path)
    path = _task_path(person, "task-1")
    kept_files.write(path, b"{}")
    kept_files.close_connections(person)
    stop = threading.Event()

    def open_write_close():
        count = 0
        while not stop.is_set():
            conn = sqlite3.connect(person / "runtime.db", timeout=5)
            with conn:
                conn.execute("UPDATE kept_files SET mtime_ns=mtime_ns+1")
            conn.close()
            count += 1
        return count

    def count_rows():
        with kept_files.readonly_probe_scope(person) as look:
            return look().execute("SELECT count(*) FROM kept_files").fetchone()[0]

    def look_once():
        return kept_files.look(count_rows)  # 看到一半正好有人写完，就换平常的连接再看一遍

    with ThreadPoolExecutor(5) as pool:
        writer = pool.submit(open_write_close)
        try:
            for _ in range(20):
                assert [f.result(timeout=30) for f in [pool.submit(look_once) for _ in range(4)]] == [1] * 4
        finally:
            stop.set()
        assert writer.result(timeout=30) > 0
