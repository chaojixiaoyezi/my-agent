"""看一眼一个不存在的人，不建他的文件夹；接收老用户的旧文件，每份只读一遍。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections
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
    person = _person(tmp_path)
    _old_tasks(person, 3)
    steps = []
    real_read, real_insert = kept_files.OlderFiles.read, kept_files._insert_older_row
    monkeypatch.setattr(kept_files.OlderFiles, "read", lambda older, path: steps.append("read") or real_read(older, path))
    monkeypatch.setattr(kept_files, "_insert_older_row", lambda *args: steps.append("store") or real_insert(*args))
    kept_files.switch_family(person, FAMILIES["user_ws_conv_session_task"])
    assert steps == ["read", "store"] * 3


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
