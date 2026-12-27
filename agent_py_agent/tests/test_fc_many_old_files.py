"""老用户的一类旧文件可能有几万份：几个读者同时读、成叠写库；中途断掉的，下次不用再读就能收走。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import message_scan
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
from agent_py_agent.cli import kept_export
from agent_py_agent.tests.kept_helpers import kept_bytes

KEPT_VIEW = False
_MANY = (kept_files._OLDER_PILES_AHEAD_COUNT + 3) * kept_files._OLDER_PILE_FILES_COUNT + 5


@pytest.fixture
def person(tmp_path):
    root = tmp_path / "owners" / "local" / "main"
    root.mkdir(parents=True)
    kept_files.declare_writable_process()
    yield root
    kept_files.close_connections(root, scope="user")
    kept_files._ORIGINALS_LEAVING.clear()  # 有的用例故意不让后台去收


def _old_wakes(root, count):
    folder = root / "workspace/runtime/workspaces/main-0123456789ab/conversations/wake_queue/handled"
    folder.mkdir(parents=True)
    made = {}
    for n in range(count):
        path = folder / f"wake-{n:04d}.json"
        made[path] = json.dumps({"wake_id": path.stem, "n": n}).encode()
        path.write_bytes(made[path])
        path.with_name(path.name + ".lock").touch()
    return made


def _readers(monkeypatch):
    names, read = set(), kept_files.OlderFiles.read

    def noted(older, path):
        names.add(threading.current_thread().name)
        return read(older, path)

    monkeypatch.setattr(kept_files.OlderFiles, "read", noted)
    return names


def test_many_old_files_are_read_side_by_side_and_all_arrive(person, monkeypatch):
    made, names = _old_wakes(person, _MANY), _readers(monkeypatch)
    family = FAMILIES["user_ws_wake_handled"]
    assert kept_files.switch_family(person, family) == {"imported": _MANY, "removed": _MANY}
    assert len(names) > 1 and all(name.startswith("older-files") for name in names)
    folder = next(iter(made)).parent
    assert list(folder.iterdir()) == []
    assert {path: kept_bytes(path) for path in made} == made
    with kept_files.read_connection(person, scope="user") as conn:
        revisions = [row[0] for row in conn.execute(
            "SELECT revision FROM kept_files WHERE family=? ORDER BY key", (family.name,))]
        changes = conn.execute("SELECT changes FROM kept_families WHERE family=?", (family.name,)).fetchone()[0]
    assert revisions == list(range(1, _MANY + 1)) and changes == _MANY


def test_a_few_old_files_need_no_extra_threads(person, monkeypatch):
    made, names = _old_wakes(person, 40), _readers(monkeypatch)
    assert kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])["imported"] == 40
    assert names == {threading.current_thread().name}
    assert {path: kept_bytes(path) for path in made} == made


def test_one_unreadable_file_among_many_stays_and_holds_up_nobody(person, monkeypatch, caplog):
    made = _old_wakes(person, _MANY)
    closed, read = list(made)[_MANY // 2], kept_files.OlderFiles.read

    def refuse(older, path):
        if path == closed:
            raise PermissionError(13, "Permission denied", str(path))
        return read(older, path)

    monkeypatch.setattr(kept_files.OlderFiles, "read", refuse)
    with caplog.at_level(logging.ERROR, logger=kept_files.__name__):
        assert kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"]) == {
            "imported": _MANY - 1, "removed": _MANY - 1}
    assert closed.read_bytes() == made[closed] and not kept_files.exists(closed)
    assert [record.getMessage().split()[0] for record in caplog.records] == ["OLDER_SOURCE_HELD"]


def test_a_fault_of_the_disk_undoes_the_whole_step(person, monkeypatch):
    made, read = _old_wakes(person, _MANY), kept_files.OlderFiles.read
    broken = list(made)[-1]

    def fail(older, path):
        if path == broken:
            raise OSError(5, "Input/output error", str(path))
        return read(older, path)

    with monkeypatch.context() as patch:
        patch.setattr(kept_files.OlderFiles, "read", fail)
        with pytest.raises(OSError, match="Input/output error"):
            kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    assert all(path.exists() for path in made)
    assert not kept_files.is_family_marked(person, FAMILIES["user_ws_wake_handled"])
    assert kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])["imported"] == _MANY


def test_what_an_interrupted_removal_left_is_removed_without_reading_it(person, monkeypatch):
    made = _old_wakes(person, _MANY)
    kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    for path, body in made.items():  # 进程在收走原件的半路上没了：行都在，原件还在，时间早于切换
        path.write_bytes(body)
        os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    kept_files.close_connections(person, scope="user")
    kept_files._CHECKED_LEGACY_FAMILIES.clear()

    def no_reading(_older, path):
        raise AssertionError(f"read again: {path.name}")

    monkeypatch.setattr(kept_files.OlderFiles, "read", no_reading)
    first = next(iter(made))
    assert kept_files.read(first) == made[first]
    assert not any(path.exists() for path in made)


def test_a_large_pile_is_removed_behind_the_scenes(person, monkeypatch):
    """接进库就算接完，人不用等几万份原件删完；删的是后台线程。"""
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    made, who, unlink = _old_wakes(person, _MANY), set(), kept_files._unlink_legacy_file_and_lock

    def noted(path, stamp):
        who.add(threading.current_thread().name)
        return unlink(path, stamp)

    monkeypatch.setattr(kept_files, "_unlink_legacy_file_and_lock", noted)
    assert kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"]) == {"imported": _MANY, "removed": 0}
    first = next(iter(made))
    assert kept_files.read(first) == made[first]
    _wait_until_empty(first.parent)
    assert who == {"older-files-away"}
    assert {path: kept_bytes(path) for path in made} == made


def _wait_until_empty(folder):
    until = time.monotonic() + 20
    while any(folder.iterdir()) and time.monotonic() < until:
        time.sleep(0.01)
    assert list(folder.iterdir()) == []


def _old_dedupe(folder, number):
    with closing(sqlite3.connect(folder / f".thread-{number:04d}.jsonl.dedupe.sqlite3")) as conn, conn:
        conn.execute("CREATE TABLE dedupe_head (id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, source TEXT NOT NULL)")
        conn.execute("CREATE TABLE dedupe_rows (slot INTEGER NOT NULL, key BLOB NOT NULL, start INTEGER NOT NULL, "
                     "size INTEGER NOT NULL, digest BLOB NOT NULL, PRIMARY KEY(slot,key))")
        conn.execute("INSERT INTO dedupe_head VALUES (1, 0, ?)", (f"source {number}",))
        conn.execute("INSERT INTO dedupe_rows VALUES (0, ?, 0, 10, ?)", (b"k" * 32, b"d" * 32))


def test_many_old_little_databases_are_read_side_by_side_too(person, monkeypatch, caplog):
    """一份聊天一个旧去重小库：两万个要一起读；读不懂的那一个丢掉，别的照接。自己建表的存储，原件当场收完才让人用。"""
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    folder = person / "conversations" / "messages"
    folder.mkdir(parents=True)
    for n in range(_MANY):
        _old_dedupe(folder, n)
    (folder / ".thread-0007.jsonl.dedupe.sqlite3").write_bytes(b"not a database " * 400)
    names, read = set(), message_scan._read_older_dedupe

    def noted(old):
        names.add(threading.current_thread().name)
        return read(old)

    monkeypatch.setattr(message_scan, "_read_older_dedupe", noted)
    with caplog.at_level(logging.WARNING, logger=message_scan.__name__):
        assert message_scan.ensure_owner_message_dedupe(person, None)
    assert len(names) > 1 and all(name.startswith("older-files") for name in names)
    said = [record.getMessage().split()[0] for record in caplog.records if record.name == message_scan.__name__]
    assert said == ["TRANSCRIPT_LEGACY_DEDUPE_SKIPPED"]
    with kept_files.read_connection(person, scope="user") as conn:
        heads = conn.execute("SELECT transcript_key, source_json FROM message_dedupe_state "
                             "WHERE kind='head' ORDER BY transcript_key").fetchall()
        rows = conn.execute("SELECT count(*) FROM message_dedupe").fetchone()[0]
    assert [tuple(row) for row in heads] == [
        (f"conversations/messages/thread-{n:04d}.jsonl", f"source {n}") for n in range(_MANY) if n != 7]
    assert rows == _MANY - 1 and list(folder.iterdir()) == []


def test_an_original_that_changed_meanwhile_is_not_thrown_away(person, monkeypatch):
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    jobs, made = [], _old_wakes(person, _MANY)
    monkeypatch.setattr(kept_files._OLDER_REMOVER, "later", jobs.append)
    kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    changed = list(made)[3]
    changed.write_bytes(b'{"n": "newer"}')
    jobs[0]()
    assert [path for path in made if path.exists()] == [changed]
    assert kept_files.read(changed) == b'{"n": "newer"}' and not changed.exists()


def _another_process(person):
    kept_files.close_connections(person, scope="user")
    kept_files._ORIGINALS_LEAVING.clear()


@pytest.mark.parametrize("remove", [kept_files.remove, kept_files.delete_row_cas])
def test_a_record_that_is_finished_takes_its_original_along(person, monkeypatch, remove):
    """后台还在慢慢收原件，一条记录已经办完、从库里删掉了：停机再启动、退回旧版，都不会把它再办一次。"""
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    jobs, made = [], _old_wakes(person, _MANY)
    monkeypatch.setattr(kept_files._OLDER_REMOVER, "later", jobs.append)
    kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    done, also_done, *rest = made
    remove(done)
    assert [path for path in made if not path.exists()] == [done] and not done.with_name(done.name + ".lock").exists()
    _another_process(person)
    assert not kept_files.exists(done) and all(kept_files.exists(path) for path in rest)
    kept_files.remove(also_done)
    kept_files.close_connections(person, scope="user")
    kept_export.export_person(person)
    assert {path: path.read_bytes() for path in made if path.exists()} == {path: made[path] for path in rest}


def test_one_who_is_undone_keeps_his_original(person, monkeypatch):
    """删掉那一条的一笔事务没有提交：行还在，原件也还在。"""
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    jobs, made = [], _old_wakes(person, _MANY)
    monkeypatch.setattr(kept_files._OLDER_REMOVER, "later", jobs.append)
    kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    with pytest.raises(ZeroDivisionError), kept_files.transaction(person, scope="user"):
        kept_files.remove(next(iter(made)))
        raise ZeroDivisionError
    assert all(path.exists() and kept_files.exists(path) for path in made)
    jobs[0]()
    assert not any(path.exists() for path in made) and kept_files._ORIGINALS_LEAVING == {}


def test_nobody_goes_through_the_folder_again_while_its_originals_are_leaving(person, monkeypatch):
    """后台还在收原件，盘点的人照样只看库：每条只见一次，也不为剩下的旧文件把整个文件夹再对一遍。"""
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 100)
    jobs, made = [], _old_wakes(person, _MANY)
    monkeypatch.setattr(kept_files._OLDER_REMOVER, "later", jobs.append)
    kept_files.switch_family(person, FAMILIES["user_ws_wake_handled"])
    done, *rest = made
    monkeypatch.setattr(kept_files.OlderFiles, "retire_one", lambda _older, _path: None)  # 刚提交，原件还没来得及跟着走
    kept_files.remove(done)
    names, cursor, eof = [], {}, False
    while not eof:
        page, cursor, eof = kept_files.probe_dir_page(done.parent, cursor, 50)
        names += page
    assert names == [path.name for path in rest]
    assert kept_files.probe_read_bytes(done) is None and kept_files.probe_file_stamp(done) is None
    monkeypatch.setattr(kept_files, "_merge_reappeared_rows_in_tx", lambda *_args: pytest.fail("went through the folder again"))
    assert kept_files.read(rest[0]) == made[rest[0]]


def test_the_gateway_removes_its_originals_before_it_opens(tmp_path, monkeypatch):
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 3)
    root = tmp_path / "gw"
    folder = root / "responses"
    folder.mkdir(parents=True)
    for n in range(10):
        (folder / f"req-{n}.json").write_text(json.dumps({"request_id": f"req-{n}", "ok": True}))
    kept_files.enable_gateway_on_startup(root)
    try:
        assert list(folder.iterdir()) == [] and kept_files.exists(folder / "req-9.json")
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_stream_records_are_taken_over_packed(tmp_path):
    root = tmp_path / "gw"
    folder = root / "requests" / "done"
    folder.mkdir(parents=True)
    body = b"".join(json.dumps({"n": n, "type": "text_delta", "text": f"part {n}"}).encode() + b"\n" for n in range(3000))
    (folder / "req-1.chunks.jsonl").write_bytes(body)
    kept_files.enable_gateway_on_startup(root)
    path = folder / "req-1.chunks.jsonl"
    try:
        assert not path.exists() and kept_files.read(path) == body
        assert kept_files.read_slice(path, 100, 50) == (body[100:150], 100)
        with kept_files.read_connection(root) as conn:
            stored = conn.execute("SELECT length(body), pending FROM kept_files WHERE family='gateway_chunk_done'").fetchone()
        assert stored[0] * 4 < len(body) and stored[1] == 0
        kept_files.export_all(root)
        assert path.read_bytes() == body
    finally:
        kept_files.close_connections(root, scope="gateway")
