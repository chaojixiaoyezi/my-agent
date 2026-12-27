"""接旧存储时坏了一部分：撤掉的只是坏的那一份，它顺带接进来的别的旧文件，原件一份都不能丢。"""
from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import threading
import weakref
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore, message_scan
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

KEPT_VIEW = False
_WAKES = FAMILIES["user_ws_wake_handled"]


@pytest.fixture
def person(tmp_path):
    root = tmp_path / "owners" / "local" / "main"
    root.mkdir(parents=True)
    kept_files.declare_writable_process()
    yield root
    kept_files.close_connections(root, scope="user")


def _old_wakes(root, count):
    folder = root / "workspace/runtime/workspaces/main-0123456789ab/conversations/wake_queue/handled"
    folder.mkdir(parents=True)
    made = {folder / f"wake-{n:04d}.json": json.dumps({"n": n}).encode() for n in range(count)}
    for path, body in made.items():
        path.write_bytes(body)
    return made


def test_an_undone_source_does_not_take_the_originals_of_others_with_it(person, caplog):
    """接一份旧索引时顺带接进了几份旧文件，随后索引里有认不得的值，整步撤掉：那几份旧文件的原件必须还在。"""
    made, said = _old_wakes(person, 3), []

    def install(_conn, _first, _older):
        assert kept_files.switch_family(person, _WAKES)["imported"] == 3
        kept_files.after_commit(person, lambda: said.append("undone"), scope="user")
        int("not a number")

    with caplog.at_level(logging.ERROR, logger=kept_files.__name__):
        assert kept_files.adopt_tables(person, "some_index", found=lambda: True, install=install)
    assert "OLDER_SOURCE_HELD source=some_index" in caplog.text and said == []
    assert {path: path.read_bytes() for path in made} == made  # 库里已经撤了，原件是唯一的一份
    assert [kept_files.read(path) for path in made] == list(made.values())
    assert not any(os.path.lexists(path) for path in made)  # 重新接过一遍，这次提交了才收走


def _task_list(folder, meta):
    with closing(sqlite3.connect(folder / ".session_tasks-session_task-list.sqlite3")) as conn, conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        conn.execute("CREATE TABLE task_changes (path TEXT PRIMARY KEY, position)")
        conn.execute("INSERT INTO task_changes VALUES ('st-1.json', ?)", ("seven" if meta["generation"] == "1" else 7,))


@pytest.mark.parametrize("generation", ["1", "one"])
def test_an_old_task_list_with_odd_values_is_rebuilt_from_the_records(person, generation, caplog):
    """旧的任务列表小库里有不是整数的值：当作读不出来，名单从记录重建，记录一条不少，旧小库收走。"""
    store = ConversationStore(person / "conversations")
    folder = store.storage.session_tasks_dir
    folder.mkdir(parents=True, exist_ok=True)
    for n in range(3):
        (folder / f"st-{n}.json").write_text(json.dumps({
            "task_id": f"st-{n}", "session_task_id": f"st-{n}", "thread_id": "thread-1", "status": "completed",
            "created_at": 100.0 + n, "updated_at": 100.0 + n}), encoding="utf-8")
    _task_list(folder.parent, {"generation": generation, "revision": "2", "complete": "1"})
    index = store.session_tasks._list_index()
    with caplog.at_level(logging.WARNING):
        assert index._rt_active(write=True)
    assert "SESSION_TASK_LIST_OLDER_INDEX_SKIPPED" in caplog.text and "OLDER_SOURCE_HELD" not in caplog.text
    with kept_files.read_connection(person, scope="user") as conn:
        listed = [row[0] for row in conn.execute("SELECT path FROM sessiontasklist_entries ORDER BY path")]
        complete = conn.execute("SELECT value FROM conv_list_meta WHERE index_kind='sessiontasklist' AND key='complete'").fetchone()
    assert listed == ["st-0.json", "st-1.json", "st-2.json"] and complete[0] == "1"
    assert not os.path.lexists(index.path)


def test_one_chat_with_an_odd_dedupe_index_does_not_stop_the_other_chats(person, caplog):
    folder = person / "conversations" / "messages"
    folder.mkdir(parents=True)
    for n in range(5):
        with closing(sqlite3.connect(folder / f".thread-{n}.jsonl.dedupe.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE dedupe_head (slot, source TEXT)")
            conn.execute("INSERT INTO dedupe_head VALUES (?, ?)", ("zero" if n == 2 else 0, f"source {n}"))
    with caplog.at_level(logging.ERROR, logger=kept_files.__name__):
        assert message_scan.ensure_owner_message_dedupe(person, None)
    assert caplog.text.count("OLDER_SOURCE_HELD") == 1 and "thread-2.jsonl" in caplog.text
    with kept_files.read_connection(person, scope="user") as conn:
        heads = [row[0] for row in conn.execute(
            "SELECT source_json FROM message_dedupe_state WHERE kind='head' ORDER BY transcript_key")]
    assert heads == ["source 0", "source 1", "source 3", "source 4"]
    assert list(folder.iterdir()) == []  # 这份索引能从聊天原文重建，读不懂的也收走


def test_a_removal_that_fails_does_not_end_the_removals_after_it(caplog):
    remover, done = kept_files._OlderRemover(), threading.Event()

    def stuck():
        raise OSError(errno.EROFS, "read-only file system")

    with caplog.at_level(logging.ERROR, logger=kept_files.__name__):
        remover.later(stuck)
        remover.later(done.set)
        assert done.wait(10)
    assert "OLDER_SOURCE_HELD source=older-files-away reason=OSError" in caplog.text


# LLM: 一批就是一个重账号的几万个路径。后台线程收完就停在“等下一批”，不能一直拿着上一批，否则内存要等下一个重账号来了才还。
# 函数用途: 收完一批、后面没有别的活时，那一批马上放掉。
def test_the_thread_lets_go_of_a_finished_batch_while_it_waits():
    remover, released = kept_files._OlderRemover(), threading.Event()

    class Batch:
        def __call__(self) -> None:
            pass

    def queue_one() -> None:  # 在后台线程里造，引用全归它自己
        batch = Batch()
        weakref.finalize(batch, released.set)
        remover.later(batch)

    remover.later(queue_one)
    assert released.wait(5)


def test_an_original_that_cannot_be_removed_costs_nothing_else(person, monkeypatch, caplog):
    """收走原件时盘变成只读：内容已经在库里，这一次使用照常成功，排在后面的收尾照常做。"""
    made, unlink, told = _old_wakes(person, 3), kept_files._unlink_legacy_file_and_lock, []
    stuck = next(iter(made))

    def fails_once(path, stamp):
        if path == stuck:
            raise OSError(errno.EIO, "input/output error")
        return unlink(path, stamp)

    monkeypatch.setattr(kept_files, "_unlink_legacy_file_and_lock", fails_once)
    with caplog.at_level(logging.ERROR, logger=kept_files.__name__), kept_files.transaction(person, scope="user"):
        kept_files.switch_family(person, _WAKES)
        kept_files.after_commit(person, lambda: told.append("others"), scope="user")
    assert told == ["others"] and [path for path in made if os.path.lexists(path)] == [stuck]
    assert [kept_files.read(path) for path in made] == list(made.values()) and "OLDER_SOURCE_HELD" in caplog.text


def test_a_database_that_appeared_later_is_not_the_one_that_was_noted(person):
    path = person / "conversations" / ".threads-thread-list.sqlite3"
    path.parent.mkdir(parents=True)
    older = kept_files.OlderFiles()
    older.drop_database(path)
    path.write_bytes(b"written by somebody else in the meantime")
    assert older.retire() is False and path.exists()


@pytest.mark.skipif(os.name == "nt", reason="链接要特权")
@pytest.mark.parametrize("put_there", ["link", "other_file"])
def test_a_file_swapped_while_it_is_read_is_not_taken_in(person, tmp_path, monkeypatch, put_there, caplog):
    """看的时候是他自己的文件，读的时候被换成指到外面的链接或另一份文件：外面的内容不能进他的库。"""
    made = _old_wakes(person, 2)
    target = list(made)[1]
    secret = tmp_path / "somebody-else.json"
    secret.write_text('{"secret": 1}', encoding="utf-8")
    native = os.open

    def swapped(path, *args, **options):
        if Path(path).name == target.name and not os.path.lexists(f"{target}.was"):
            os.rename(target, f"{target}.was")
            if put_there == "link":
                os.symlink(secret, target)
            else:
                os.link(secret, target)
        return native(path, *args, **options)

    monkeypatch.setattr(os, "open", swapped)
    with caplog.at_level(logging.ERROR, logger=kept_files.__name__):
        assert kept_files.switch_family(person, _WAKES)["imported"] == 1
    with pytest.raises(FileNotFoundError):
        kept_files.read(target)
    assert "OLDER_SOURCE_HELD" in caplog.text
    assert secret.read_text(encoding="utf-8") == '{"secret": 1}' and os.path.lexists(target)


@pytest.mark.skipif(os.name == "nt", reason="链接要特权")
@pytest.mark.parametrize("moment", ["before_reading", "before_removing"])
def test_a_folder_that_becomes_a_link_leads_to_nobody_elses_database(person, tmp_path, moment):
    """旧小库所在的文件夹中途被换成通向别人文件夹的链接：别人的库读不进来，也删不掉。"""
    folder, other = person / "conversations" / "messages", tmp_path / "owners" / "local" / "other" / "messages"
    for place, body in ((folder, "mine"), (other, "theirs")):
        place.mkdir(parents=True)
        with closing(sqlite3.connect(place / "small.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE notes(body)")
            conn.execute("INSERT INTO notes VALUES(?)", (body,))
    older, mine, theirs = kept_files.OlderFiles(), folder / "small.sqlite3", other / "small.sqlite3"

    def swap():
        folder.rename(folder.with_name("messages-was"))
        folder.symlink_to(other)

    if moment == "before_reading":
        native = sqlite3.connect
        with pytest.MonkeyPatch.context() as patch, pytest.raises(kept_files.NoFollowPathError):
            patch.setattr(sqlite3, "connect", lambda *args, **options: (swap(), native(*args, **options))[1])
            with older.database(mine) as conn:
                conn.execute("SELECT body FROM notes").fetchall()
    else:
        with older.database(mine) as conn:
            assert conn.execute("SELECT body FROM notes").fetchall() == [("mine",)]
        swap()
    older.retire()
    with closing(sqlite3.connect(theirs)) as conn:
        assert conn.execute("SELECT body FROM notes").fetchall() == [("theirs",)]
