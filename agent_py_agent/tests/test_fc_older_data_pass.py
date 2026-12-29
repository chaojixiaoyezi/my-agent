"""升级后第一次启动：后台替大家先把旧数据转好。谁先开口，只等他自己要用的那几样；停机、出错都不丢东西。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.packed_body import unpack
from agent_py_agent.agent.conversation import ConversationStore, message_scan, usage_index
from agent_py_agent.agent.conversation import store_usage as usage
from agent_py_agent.agent.gateway_parts import older_data_pass
from agent_py_agent.agent.gateway_parts import supervisor as supervisor_loop
from agent_py_agent.agent.gateway_parts.older_data_pass import OlderDataPass
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
from agent_py_agent.agent.user_space.storage_migration import foreground_activity, is_speaking
from agent_py_agent.cli import kept_export
from agent_py_agent.cli import supervisor as supervisor_cli

KEPT_VIEW = False
_TALKS = "workspace/runtime/workspaces/main-0123456789ab/conversations"
_WAKES = f"{_TALKS}/wake_queue/handled"


@pytest.fixture
def homes(tmp_path):
    main = tmp_path / "home/owners/local/main"
    others = [tmp_path / f"home/owners/providers/feishu/users/ou_{n}" for n in range(3)]
    gateway = main / "workspace/runtime/services/gateway"
    for home in (*others, main, gateway):
        home.mkdir(parents=True)
    kept_files.declare_writable_process()
    yield gateway, tmp_path / "home/owners", main, others
    for home in (*others, main):
        kept_files.close_connections(home, scope="user")
    kept_files.close_connections(gateway, scope="gateway")


def _request(thread, number):
    return {"thread_id": thread, "event_id": f"event-{number}", "request_id": f"request-{number % 2}", "source": "test",
            "now": 5.0 + number, "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": number + 1,
                                                 "models": ["test-model"]}}


def _old_ledgers(home, names):
    folder = home / _TALKS / "model_usage"
    folder.mkdir(parents=True)
    for name in names:
        lines = [usage_index.serialize_usage_event_line(usage._thread_model_usage_event(_request(name, n))) for n in range(4)]
        (folder / f"{name}.jsonl").write_bytes(b"".join(lines))
    return folder


def _old_dedupes(home, count):
    folder = home / _TALKS / "messages"
    folder.mkdir(parents=True, exist_ok=True)
    for n in range(count):
        with closing(sqlite3.connect(folder / f".thread-{n}.jsonl.dedupe.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE dedupe_head (slot, source TEXT)")
            conn.execute("INSERT INTO dedupe_head VALUES (0, ?)", (f"source {n}",))
    return folder


def _old_home(home, count=5):
    made = {home / _WAKES / f"wake-{n}.json": json.dumps({"n": n}).encode() for n in range(count)}
    (home / _WAKES).mkdir(parents=True)
    for path, body in made.items():
        path.write_bytes(body)
        path.with_name(path.name + ".lock").touch()
    _old_ledgers(home, [f"thread-{n}" for n in range(count)])
    _old_dedupes(home, count)
    return made


def _rows(home, sql):
    with kept_files.read_connection(home, scope="user") as conn:
        return [tuple(row) for row in conn.execute(sql)]


def _all_usage(home):
    return (_rows(home, "SELECT * FROM model_usage_events ORDER BY thread_id, byte_offset"),
            [(*row[:3], json.loads(unpack(row[3]))) for row in _rows(
                home, "SELECT thread_id, scope_key, last_offset, state FROM model_usage_totals ORDER BY 1, 2")],
            _rows(home, "SELECT * FROM model_usage_source_issues"))


def _run(gateway, owners, main, stop=None):
    said = []
    OlderDataPass(gateway, owners, main, said.append).run(stop or threading.Event())
    return said


def test_everybody_is_ready_after_the_first_start_and_the_next_start_only_looks_at_the_mark(homes, monkeypatch):
    gateway, owners, main, others = homes
    made = {path: body for home in (main, *others) for path, body in _old_home(home).items()}
    said = _run(gateway, owners, main)
    assert [line.split()[0] for line in said] == ["status=started", "status=everybody_answers_at_once", "status=done"]
    assert said[0].endswith("left=12") and said[2].endswith("left_for_first_use=0")
    assert {path: kept_files.read(path) for path in made} == made
    for home in (main, *others):
        assert not any((home / _WAKES).iterdir())
        assert not any((home / _TALKS / "messages").iterdir())
        assert not any(name.endswith(".jsonl") for name in os.listdir(home / _TALKS / "model_usage"))
        assert ConversationStore(home / _TALKS).model_usage.summary("thread-3")["event_count"] == 4
        assert _rows(home, "SELECT count(*) FROM message_dedupe_state") == [(5,)]
    monkeypatch.setattr(OlderDataPass, "_people", lambda *_args: pytest.fail("looked at the people again"))
    assert _run(gateway, owners, main) == []


def _open(gateway, owners, main, checkpoint=lambda _progress: None):
    said = []
    OlderDataPass(gateway, owners, main, said.append).before_opening(checkpoint)
    return said


@pytest.mark.parametrize("count", [1000, 10000])
def test_one_listing_and_fixed_cost_per_old_lock(homes, monkeypatch, count):
    gateway, owners, main, others = homes
    folders = [main / "conversations/tasks", others[0] / _TALKS / "threads"]
    for folder in folders:
        folder.mkdir(parents=True)
        for i in range(count):
            (folder / f"{i}.json.lock").touch()
    kept_files.adopt_tables(gateway, "gw_older_data_done", scope="gateway", found=lambda: False, install=lambda *_: None)
    calls = Counter()

    def watch(key, real):
        def call(*args, **kwargs):
            calls[key] += 1
            return real(*args, **kwargs)
        return call

    with monkeypatch.context() as patch:
        for key in ("scandir", "stat", "open", "fstat", "unlink", "close"):
            patch.setattr(os, key, watch(key, getattr(os, key)))
        assert sum(older_data_pass._clear_folder(main, ("conversations", "tasks"))) == count
    assert calls["scandir"] == 1 and calls["unlink"] == count and calls["open"] == calls["close"]
    print(count, calls)
    assert calls.total() <= (5 if sys.platform == "darwin" else 6) * count + 9
    assert _open(gateway, owners, main) == [] and len(os.listdir(folders[1])) == count  # 开门不等空锁
    assert _run(gateway, owners, main)[-1].startswith("status=done")
    assert not any(any(folder.iterdir()) for folder in folders)
    monkeypatch.setattr(older_data_pass, "_clear_folder", lambda *_a, **_k: pytest.fail("重复清锁"))
    assert _run(gateway, owners, main) == _open(gateway, owners, main) == []


def test_only_empty_single_unbacked_record_locks_go(homes, monkeypatch):
    gateway, owners, main, others = homes
    directory = main / _TALKS / "tasks"
    keep = [main / part / "x.lock" for part in ("workspace", "tasks/run/work", "runs/d/run/work", "memory",
            "data/plugins", "workspace/runtime/workspaces/no", "memory_archive/tool_outputs", _TALKS + "/tasks/id")]
    keep += [directory.parent / "guidance_dedupe/.one.transition.lock", directory / "live.lock",
             directory / "live.sqlite3.generation.lock", directory / "multi.lock", directory / "link.lock",
             directory / "replaced.lock"]
    for path in keep[:-2]:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
    (directory / "live").touch()
    (directory / "live.sqlite3").touch()
    keep[-6].write_bytes(b"held")
    (directory / "other").hardlink_to(keep[-3])
    keep[-2].symlink_to(keep[0])
    keep[-1].touch()
    (directory.parent / "threads").symlink_to(keep[0].parent)
    victims = [others[0] / "data/context" / name for name in ("calibration.json.lock", "gone.sqlite3.generation.lock")]
    victims[0].parent.mkdir(parents=True)
    for victim in victims:
        victim.touch()
    opened = os.open
    def swap(name, *args, **kwargs):
        fd = opened(name, *args, **kwargs)
        if name == "replaced.lock":
            keep[-1].rename(directory / "first")
            keep[-1].touch()
        return fd

    monkeypatch.setattr(os, "open", swap)
    _run(gateway, owners, main)
    assert not any(victim.exists() for victim in victims) and all(p.exists() for p in keep)


@pytest.mark.parametrize("when", ["opening", "locked", "checked", "unlinked", "marked"])
def test_interrupted_lock_removal_resumes(homes, monkeypatch, when):
    gateway, owners, main, _ = homes
    folder = main / "conversations/threads"
    folder.mkdir(parents=True)
    lock = folder / ".thread-test.json.agent-thread.lock"
    lock.touch()
    target = kept_files if when == "marked" else os
    name = {"opening": "open", "unlinked": "unlink", "marked": "adopt_tables"}.get(when, "stat")
    real = getattr(target, name)
    def interrupt(*args, **kwargs):
        if (args[1] == older_data_pass._LOCKS_DONE if when == "marked" else
                args[0] == (lock.name[:-5] if when == "locked" else lock.name)):
            if when in ("checked", "unlinked", "marked"):
                real(*args, **kwargs)
            raise SystemExit
        return real(*args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(SystemExit):
        patch.setattr(target, name, interrupt)
        _run(gateway, owners, main)
    assert kept_files.is_name_marked(gateway, older_data_pass._LOCKS_DONE, scope="gateway") == (when == "marked")
    _run(gateway, owners, main)
    assert not lock.exists()


@pytest.mark.parametrize("held", [True, False])
def test_other_process_keeps_its_write_and_reopens_unlinked_inode(homes, held):
    gateway, _, main, _ = homes
    path = main / "conversations/tasks/one.json"
    path.parent.mkdir(parents=True)
    lock = path.with_suffix(".json.lock")
    script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.common import json_io as io
path, held = Path(sys.argv[1]), int(sys.argv[2])
acquire, seen = io._flock_descriptor, []
def take(fd, *, blocking):
    seen.append(os.fstat(fd).st_ino)
    if not held and len(seen) == 1:
        input('opened\\n')
    acquire(fd, blocking=blocking)
io._flock_descriptor = take
with io._locked_file_path(path) as fd:
    if held:
        input('locked\\n')
    assert len(seen) == (1 if held else 2) and os.path.samestat(os.fstat(fd), path.with_suffix('.json.lock').stat())
    path.write_text('published')
"""
    with subprocess.Popen([sys.executable, "-B", "-c", script, str(path), str(int(held))],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
        assert writer.stdout.readline().strip() == ("locked" if held else "opened")
        assert [None for _ in older_data_pass._clear_old_locks(main, gateway)]
        assert lock.exists() == held
        writer.communicate("\n", timeout=30)
        assert writer.returncode == 0
    assert path.read_text() == "published" and lock.exists()


def test_everybody_is_converted_before_the_door_opens_and_the_background_has_nothing_left(homes, monkeypatch):
    gateway, owners, main, others = homes
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 1)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 16)
    made = {path: body for home in (main, *others) for path, body in _old_home(home, 30).items()}
    together, take = threading.Barrier(4), older_data_pass._needed_to_answer

    def needed(home):
        together.wait(20)  # 四个人真的是一起转的
        return take(home)

    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    shown, said = [], []
    monkeypatch.setattr(older_data_pass, "_LOOK_AGAIN_SECONDS", 0.001)
    older = OlderDataPass(gateway, owners, main, said.append)
    older.before_opening(shown.append)
    assert said[0].startswith("status=before_opening people=4 ") and said[1].endswith("left_for_later=0")
    assert shown[0].startswith("正在把旧版留下的数据接进数据库：4 个人里转完了 0 个") and len(set(shown)) > 3
    assert {path: kept_files.read(path) for path in made} == made
    monkeypatch.setattr(OlderDataPass, "_people", lambda *_args: pytest.fail("looked at the people again"))
    older.run(threading.Event())
    assert not kept_files.originals_waiting() and not any(path.exists() for path in made)
    assert _run(gateway, owners, main) == _open(gateway, owners, main) == []


def test_the_door_does_not_wait_for_the_old_files_to_go_away_and_the_mark_does(homes, monkeypatch):
    """旧文件收得慢也照常开门；全收完才记成转完，中途被杀，下次启动接着收。"""
    gateway, owners, main, _others = homes
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 1)
    made, may_go, take_away, said = _old_home(main, 30), threading.Event(), kept_files.OlderFiles.retire_from, []

    def slowly(*args):
        assert threading.current_thread().name != "older-files-away" or may_go.wait(20)
        return take_away(*args)

    monkeypatch.setattr(kept_files.OlderFiles, "retire_from", slowly)
    older = OlderDataPass(gateway, owners, main, said.append)
    older.before_opening(lambda _progress: None)
    try:
        assert said[-1].endswith("left_for_later=0") and all(path.exists() for path in made)
        assert {path: kept_files.read(path) for path in made} == made
        assert not kept_files.is_name_marked(gateway, older_data_pass._EVERYBODY_DONE, scope="gateway")
        stopped = threading.Event()
        stopped.set()
        older.run(stopped)
        assert said[-1].startswith("status=stopped")
        assert not kept_files.is_name_marked(gateway, older_data_pass._EVERYBODY_DONE, scope="gateway")
    finally:
        may_go.set()
    older.run(threading.Event())
    assert said[-1].endswith("left_for_first_use=0") and not any(path.exists() for path in made)
    assert kept_files.is_name_marked(gateway, older_data_pass._EVERYBODY_DONE, scope="gateway")


def test_the_door_opens_in_time_and_the_rest_is_converted_afterwards(homes, monkeypatch):
    gateway, owners, main, others = homes
    monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
    made = {path: body for home in (main, *others) for path, body in _old_home(home).items()}
    clock, take, taken = [0.0], older_data_pass._needed_to_answer, []

    def needed(home):
        yield from take(home)
        taken.append(home)
        clock[0] += 200.0  # 每个人算 200 秒：转完两个就到点

    monkeypatch.setattr(older_data_pass.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(older_data_pass, "_BEFORE_OPENING_SECONDS", 300)
    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    said = []
    older = OlderDataPass(gateway, owners, main, said.append)
    older.before_opening(lambda _progress: None)
    assert len(taken) == 2 and said[1].endswith("left_for_later=6")
    monkeypatch.undo()
    older.run(threading.Event())
    assert said[2].endswith("left=10") and said[-1].endswith("left_for_first_use=0")
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


def test_one_with_very_much_data_does_not_keep_the_others_waiting(homes, monkeypatch):
    """数据特别多的那个转一会儿就先放下，等数据不多的人都好了再接着转；转到一半的那一类整笔撤掉，最后一份不少。"""
    gateway, owners, main, others = homes
    monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
    made = {path: body for home in (main, *others) for path, body in _old_home(home).items()}
    clock, take, ready, begun = [0.0], older_data_pass._needed_to_answer, [], []
    monkeypatch.setattr(OlderDataPass, "_people", lambda _self, _stop: [main, *others])

    def needed(home):
        begun.append(home)
        for _ in take(home):
            clock[0] += 5.0 if home == main else 0.01
            yield
        ready.append(home)

    monkeypatch.setattr(older_data_pass.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    assert _open(gateway, owners, main)[-1].endswith("left_for_later=0")
    assert begun == [main, *others, main] and ready == [*others, main]
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


def test_a_start_that_is_called_off_leaves_whole_files_and_free_databases(homes, monkeypatch):
    gateway, owners, main, others = homes
    made = {path: body for home in (main, *others) for path, body in _old_home(home, 60).items()}
    read, begun = kept_files.OlderFiles.read, threading.Event()

    class CalledOff(Exception):
        pass

    def slowly(older, path):
        begun.set()
        time.sleep(0.01)
        return read(older, path)

    def checkpoint(_progress):
        if begun.is_set():
            raise CalledOff

    monkeypatch.setattr(kept_files.OlderFiles, "read", slowly)
    with pytest.raises(CalledOff):
        _open(gateway, owners, main, checkpoint)
    assert not [one for one in threading.enumerate() if one.name.startswith("older-data")]
    for home in (main, *others):
        with kept_files.transaction(home, scope="user", wait_ms=0) as conn:
            kept = {key for (key,) in conn.execute("SELECT key FROM kept_files WHERE family='user_ws_wake_handled'")}
        assert len(kept) in (0, 60)  # 一类要么整笔接进去，要么一份不少地留在原处
        assert kept or all(path.exists() for path in made if home in path.parents)
    monkeypatch.setattr(kept_files.OlderFiles, "read", read)
    assert _open(gateway, owners, main)[-1].endswith("left_for_later=0")
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


def test_one_whose_data_cannot_be_read_does_not_keep_the_door_shut(homes, monkeypatch):
    gateway, owners, main, others = homes
    made = {path: body for home in (main, *others) for path, body in _old_home(home).items()}
    take = older_data_pass._needed_to_answer

    def needed(home):
        if home == others[1]:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return take(home)

    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    assert _open(gateway, owners, main)[-1].endswith("left_for_later=1")
    assert {path for path in made if path.exists()} == {path for path in made if others[1] in path.parents}
    monkeypatch.setattr(older_data_pass, "_needed_to_answer", take)
    assert _run(gateway, owners, main)[-1].endswith("left_for_first_use=0")
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


@pytest.mark.parametrize("what", ["the list", "the mark"])
def test_a_list_that_cannot_be_read_does_not_keep_the_door_shut(homes, monkeypatch, caplog, what):
    gateway, owners, main, _others = homes
    _old_home(main)

    def broken(*_args, **_kwargs):
        raise PermissionError("owners")

    with monkeypatch.context() as patch:
        if what == "the list":
            patch.setattr(older_data_pass, "discover_owner_home_page", broken)
        else:
            patch.setattr(OlderDataPass, "_is_done", broken)
        older = OlderDataPass(gateway, owners, main, lambda _line: None)
        older.before_opening(lambda _progress: None)
    assert "OLDER_DATA_PASS_NOT_LISTED" in caplog.text
    older.run(threading.Event())  # 开门以后后台再列一次
    assert not any((main / _WAKES).iterdir()) and older._is_done(older_data_pass._EVERYBODY_DONE)


def test_a_list_with_gaps_is_never_the_whole_list(homes, monkeypatch):
    gateway, owners, main, _others = homes
    whole = older_data_pass.discover_owner_home_page
    with monkeypatch.context() as patch:
        patch.setattr(older_data_pass, "discover_owner_home_page", lambda *args, **kwargs: replace(whole(*args, **kwargs), incomplete=True))
        assert _open(gateway, owners, main)[-1].endswith("left_for_later=0")
    # 没列全的，下次启动再看一遍
    assert not OlderDataPass(gateway, owners, main, print)._is_done(older_data_pass._EVERYBODY_DONE)
    _open(gateway, owners, main)
    assert OlderDataPass(gateway, owners, main, print)._is_done(older_data_pass._EVERYBODY_DONE)


def test_a_disk_that_does_not_answer_does_not_keep_the_door_shut(homes, monkeypatch, caplog):
    gateway, owners, main, _others = homes
    answers = threading.Event()
    monkeypatch.setattr(older_data_pass, "_BEFORE_OPENING_SECONDS", 0.2)
    monkeypatch.setattr(older_data_pass, "_LAST_PIECE_SECONDS", 0.2)
    monkeypatch.setattr(older_data_pass, "_LOOK_AGAIN_SECONDS", 0.01)
    made, take, stuck = _old_home(main), older_data_pass._needed_to_answer, []

    def needed(home):
        if home == main and not stuck:  # 只有头一回不回来
            stuck.append(home)
            answers.wait(20)
        return take(home)

    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    said, began = [], time.monotonic()
    older = OlderDataPass(gateway, owners, main, said.append)
    try:
        older.before_opening(lambda _progress: None)
        assert said[-1].startswith("status=opening") and not said[-1].endswith("left_for_later=0")
        assert time.monotonic() - began < 10 and "OLDER_DATA_PASS_STUCK" in caplog.text
        assert not older._is_done(older_data_pass._EVERYBODY_DONE)
        older.run(threading.Event())  # 它手上的那个人没有漏掉，后台接着转
        assert said[-1].endswith("left_for_first_use=0") and not any(path.exists() for path in made)
    finally:
        answers.set()


def test_a_mark_that_cannot_be_written_does_not_keep_the_door_shut(homes, monkeypatch, caplog):
    gateway, owners, main, _others = homes
    made, adopt = _old_home(main), kept_files.adopt_tables

    def no_mark(root, name, **kwargs):
        if name == older_data_pass._EVERYBODY_DONE:
            raise sqlite3.OperationalError("disk I/O error")
        return adopt(root, name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(kept_files, "adopt_tables", no_mark)
        assert _open(gateway, owners, main)[-1].endswith("left_for_later=0")
    assert "OLDER_DATA_PASS_NOT_NOTED" in caplog.text and not any(path.exists() for path in made)
    assert _open(gateway, owners, main)[-1].endswith("left_for_later=0")  # 下次启动再看一遍，这次记上了
    assert OlderDataPass(gateway, owners, main, print)._is_done(older_data_pass._EVERYBODY_DONE)


def test_the_start_says_that_it_is_still_starting_and_goes_on_when_that_cannot_be_written(tmp_path, monkeypatch, caplog):
    from agent_py_agent.agent.common.startup_checkpoint import startup_checkpoint, startup_checks
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli import gateway_run_command as run

    clock, said, broken = [100.0], [], []

    def heartbeat(path, facts):
        if broken:
            raise OSError(28, "No space left on device")
        said.append((clock[0], facts["status"], facts["pid"], facts["starting_note"]))

    monkeypatch.setattr(run.io, "write_json_file_atomic", heartbeat)
    boot = run.GatewayStartup(gateway_paths_from_root(tmp_path), None, {"pid": 77}, None)
    starting = boot.heartbeat

    def wait(seconds):
        for _ in range(int(seconds * 2)):
            clock[0] += .5
            startup_checkpoint(f"做完了 {int((clock[0] - 100) * 2)} 步")
        return clock[0] >= 125

    monkeypatch.setattr(starting.done, "wait", wait)
    with startup_checks(boot.check):
        startup_checkpoint("做完了 0 步")
        starting.write()
        starting.run()
    assert said == [(100.0, "starting", 77, "做完了 0 步"), (110.0, "starting", 77, "做完了 20 步"), (120.0, "starting", 77, "做完了 40 步")]
    broken.append(True)
    starting.write()
    assert "No space left" in caplog.text

    def called_off(**kwargs):
        raise KeyboardInterrupt

    with startup_checks(called_off), pytest.raises(KeyboardInterrupt):
        startup_checkpoint("")


def test_who_waits_for_the_start_sees_how_far_it_is(tmp_path, capsys):
    from agent_py_agent.agent.gateway_parts.status_rendering import StartupProgress, starting_sample

    identity = {"host_id": "test", "pid": 77, "start_time": "this-birth"}
    record = {**identity, "kind": "my-agent-gateway"}
    progress = StartupProgress()
    progress.show({})  # 还没有心跳
    for pid, note in ((76, "上一个网关的"), (77, "共 28 步，做完了 3 步"), (77, "共 28 步，做完了 3 步"), (77, "共 28 步，做完了 9 步"), (77, None)):
        pulse = {"pid": pid, "process_identity": identity, "status": "starting", "starting_note": note}
        progress.show(starting_sample(record, {}, pulse, identity))
    assert capsys.readouterr().err.splitlines() == [
        "网关正在启动：共 28 步，做完了 3 步，已 0 秒", "网关正在启动：共 28 步，做完了 9 步，已 0 秒"]


@pytest.mark.parametrize("starts_for, opens_at, waited", [
    (200, 200, 200),  # 两次查看之间从“还在启动”变成“开门了”：不能当成没起来
    (200, 210, 210),  # 转完了，过 10 秒才开门
    (200, 10**9, 320),  # 两个入口都从最后一次进展等 120 秒
    (0, 10**9, 30),  # 从来没说过“还在启动”：和以前一样等 30 秒
])
def test_both_waits_last_until_the_door_is_open_however_long_the_gateway_is_starting(monkeypatch, starts_for, opens_at, waited):
    """升级后的第一次启动比平常久：网关自己还在报“正在启动”，start-all 和守护进程就接着等，等到了才往下走。"""
    now = [0.0]

    class Watch:
        _stop_requested, _paths = False, SimpleNamespace(pid="pid")
        _starting = {"starting_step": "接管旧数据"}

        def __init__(self, *_args, **_kwargs):
            pass

        def gateway_is_still_starting(self):
            self._startup = SimpleNamespace(deadline=now[0] + 120)
            return now[0] < starts_for

        def _is_gateway_healthy(self, **_quiet):
            return now[0] >= opens_at

        def _log_error(self, _text):
            pass

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    report = SimpleNamespace(pid=7, load_error=None)
    for module in (supervisor_cli, supervisor_loop):
        monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(module, "get_running_pid_report", lambda *_args, **_kwargs: report)
    monkeypatch.setattr(supervisor_cli, "GatewaySupervisor", Watch)
    opened, agent = opens_at < 10**9, SimpleNamespace(config=SimpleNamespace(config_path="agent.yaml"))
    assert supervisor_cli._wait_for_gateway_ready(SimpleNamespace(pid="pid"), agent) == ((7, True) if opened else None)
    assert waited - 1 <= now[0] <= waited + 1
    now[0] = 0.0
    monkeypatch.setattr(supervisor_loop, "complete_gateway_start", lambda _supervisor, _process, pid: pid)
    monkeypatch.setattr(supervisor_loop, "_observe_supervisor_failure", lambda *_args: None)
    child = SimpleNamespace(pid=7, poll=lambda: None)
    assert supervisor_loop._wait_for_gateway_start(Watch(), child) == (7 if opened else None)
    assert waited - 1 <= now[0] <= waited + (1 if opened else 91)


def _old_tokens(home, turns=3):
    """1208 的用量账：逐轮的在小库里，旁边一份给人看的汇总。"""
    folder = home / "memory_archive/tokens"
    folder.mkdir(parents=True)
    rows = [{"turn_id": f"turn-{n}", "created_at": f"2026-12-0{n + 1}T00:00:00", "input_tokens": 10, "output_tokens": 5,
             "tool_tokens": 1, "turn_total": 16} for n in range(turns)]
    with closing(sqlite3.connect(folder / "myagent.sqlite3")) as conn, conn:
        conn.executescript("""PRAGMA user_version=1;
            CREATE TABLE token_summary (id INTEGER PRIMARY KEY CHECK (id=1), turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE token_turns (ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL UNIQUE, turn_total TEXT NOT NULL, payload TEXT NOT NULL);""")
        conn.execute("INSERT INTO token_summary VALUES (1, ?, ?, ?)", (turns, str(16 * turns), rows[0]["created_at"]))
        conn.executemany("INSERT INTO token_turns VALUES (?, ?, ?, ?)",
                         [(n + 1, row["turn_id"], str(row["turn_total"]), json.dumps(row)) for n, row in enumerate(rows)])
    (folder / "myagent.json").write_text(json.dumps({"session_id": "myagent", "turn_count": turns, "cumulative_tokens": 16 * turns,
                                                     "created_at": rows[0]["created_at"], "latest": rows[-1]}))
    return {path: path.read_bytes() for path in folder.iterdir()}


@pytest.mark.parametrize("taken_over", ["nothing", "only the summary", "everything"])
def test_the_way_back_works_for_one_who_has_not_spoken_since_the_upgrade(homes, taken_over):
    """旧数据替他接好了、他还没说过话，这时退回：账本接了一半的也不能拒绝，逐轮的账一笔不少。"""
    _gateway, _owners, main, _others = homes
    made = _old_tokens(main)
    steps = older_data_pass._needed_to_answer(main)
    if taken_over == "only the summary":
        kept_files.take_over_family(main, FAMILIES["user_token_ledger"])
        assert not (main / "memory_archive/tokens/myagent.json").exists()
    elif taken_over == "everything":
        assert len(list(steps)) > len(FAMILIES) / 2
        assert _rows(main, "SELECT turn_count, cumulative_tokens FROM tok_summary") == [(3, "48")]
        assert not any(path.exists() for path in made)
    kept_export.export_person(main)
    json_path, database = main / "memory_archive/tokens/myagent.json", main / "memory_archive/tokens/myagent.sqlite3"
    assert json.loads(json_path.read_bytes()) == json.loads(made[json_path])
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT turn_count, cumulative_tokens FROM token_summary").fetchall() == [(3, "48")]
        assert [row[0] for row in conn.execute("SELECT turn_id FROM token_turns ORDER BY ordinal")] == ["turn-0", "turn-1", "turn-2"]
    assert kept_export.count_person(main) == (0, 0)


def test_the_last_one_to_speak_comes_first_and_the_bulky_rest_comes_after_everybody(homes, monkeypatch):
    gateway, owners, main, others = homes
    done = []
    for name in ("_needed_to_answer", "_the_rest"):
        monkeypatch.setattr(older_data_pass, name, lambda home, name=name: done.append((name, home)) or iter(()))
    for age, home in ((300, others[0]), (100, others[1]), (200, main)):
        (home / "runtime.db").touch()
        os.utime(home / "runtime.db", (time.time() - age, time.time() - age))
    _run(gateway, owners, main)
    order = [others[1], main, others[0], others[2]]
    assert done == [("_needed_to_answer", home) for home in order] + [("_the_rest", home) for home in order]


def test_one_who_fails_is_tried_once_more_and_then_left_for_his_first_use(homes, monkeypatch):
    gateway, owners, main, others = homes
    tried, broken = [], {others[0]: 1, others[1]: 2}

    def needed(home):
        tried.append(home)
        if broken.get(home, 0) > 0:
            broken[home] -= 1
            raise sqlite3.OperationalError("database is locked")
        return iter(())

    monkeypatch.setattr(older_data_pass, "_needed_to_answer", needed)
    said = _run(gateway, owners, main)
    assert len(tried) == 6 and tried.count(others[0]) == tried.count(others[1]) == 2
    assert said[-1].endswith("left_for_first_use=1")
    assert _run(gateway, owners, main)[-1].endswith("left_for_first_use=0")  # 没有记成转完，下次启动又来一遍


def test_one_who_begins_to_speak_gets_his_database_at_once_and_is_finished_after_the_others(homes, monkeypatch):
    """转到一半他开口了：写了一半的整笔撤掉，库马上让出来；先去转别人的，他说完再回来转完。"""
    gateway, owners, main, others = homes
    made = {path: body for home in (main, others[0]) for path, body in _old_home(home, 60).items()}
    for age, home in ((200, others[0]), (100, main)):
        (home / "runtime.db").touch()
        os.utime(home / "runtime.db", (time.time() - age, time.time() - age))
    read, speaking, finished = kept_files.OlderFiles.read, ExitStack(), []
    look = older_data_pass.OlderDataPass._take_over

    def noted(older, path):
        if main in path.parents and len(finished) == 0 and not is_speaking(main):
            speaking.enter_context(foreground_activity(main))
        return read(older, path)

    def looked(self, one, leaving, rest):
        (home, _work), result = one, look(self, one, leaving, rest)
        if home == main and not result and is_speaking(main):
            assert all(path.exists() for path in made if main in path.parents)
            with kept_files.transaction(main, scope="user", wait_ms=0) as conn:  # 他这句话马上就能写
                assert conn.execute("SELECT count(*) FROM kept_files").fetchone()[0] == 0
        finished.extend([home] if result else [])
        if len(finished) == 3 * len(others):  # 别人都转好、空锁也收了，他这句话才说完
            speaking.close()
        return result

    monkeypatch.setattr(kept_files.OlderFiles, "read", noted)
    monkeypatch.setattr(older_data_pass.OlderDataPass, "_take_over", looked)
    assert _run(gateway, owners, main)[-1].endswith("left_for_first_use=0")
    assert finished == [*finished[:9], main, main, main] and main not in finished[:9]
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


def test_a_stop_in_the_middle_loses_nothing_and_leaves_the_database_free(homes, monkeypatch):
    gateway, owners, main, _others = homes
    made, stop, read = _old_home(main, 60), threading.Event(), kept_files.OlderFiles.read
    seen = []

    def noted(older, path):
        seen.append(path)
        if len(seen) == 20:
            stop.set()
        return read(older, path)

    monkeypatch.setattr(kept_files.OlderFiles, "read", noted)
    said = _run(gateway, owners, main, stop)
    assert said[-1].startswith("status=stopped") and len(seen) < 60
    assert all(path.exists() for path in made) and not kept_files.is_family_marked(main, FAMILIES["user_ws_wake_handled"])
    with kept_files.transaction(main, scope="user", wait_ms=0) as conn:  # 没有谁还占着他的库
        assert conn.execute("SELECT count(*) FROM kept_files").fetchone()[0] == 0
    _run(gateway, owners, main)
    assert {path: kept_files.read(path) for path in made} == made and not any(path.exists() for path in made)


def test_who_speaks_first_takes_only_his_own_conversation(homes, monkeypatch):
    """几万份旧账本里，问一句只接眼前这个会话的那一份；后台接完以后，和一次全接的一行不差。"""
    gateway, owners, main, others = homes
    names = [f"thread-{n}" for n in range(9)]
    for home in others[:2]:
        twice = _old_ledgers(home, names) / "thread-8.jsonl"
        twice.write_bytes(twice.read_bytes() * 2)  # 同一笔记了两次的，原件留着
    whole, piecemeal = (ConversationStore(home / _TALKS).model_usage for home in others[:2])
    assert whole.summary("thread-2")["event_count"] == 4
    assert [path.stem for path in (others[0] / _TALKS / "model_usage").glob("*.jsonl")] == ["thread-8"]
    monkeypatch.setattr(usage_index, "_USAGE_BATCH_LEDGERS_COUNT", 3)
    folder = others[1] / _TALKS / "model_usage"
    left = lambda: sorted(path.stem for path in folder.glob("*.jsonl"))  # noqa: E731
    for store in (whole, piecemeal):
        store._require_thread = lambda name: name
        store.append_once(_request("thread-2", 7))
    assert left() == sorted(set(names) - {"thread-2"})
    assert piecemeal.summary("thread-5")["event_count"] == 4 and left() == sorted(set(names) - {"thread-2", "thread-5"})
    piecemeal.append_once(_request("thread-new", 1))
    whole.append_once(_request("thread-new", 1))
    waiting = {row[0] for row in _rows(others[1], "SELECT stem FROM model_usage_source_issues WHERE reason='pending_adoption'")}
    assert waiting == set(left())  # 还在外面的，谁都看得出来
    assert _run(gateway, owners, main)[-1].endswith("left_for_first_use=0")
    assert _all_usage(others[1]) == _all_usage(others[0]) and left() == ["thread-8"]


def test_two_who_want_the_same_ledger_leave_no_false_note(homes, monkeypatch):
    """后台读到一半，本人先接好、把原件收走了：后台手上那份不算数，不留下一笔“读不懂”。"""
    home, seen = homes[3][0], []
    _old_ledgers(home, [f"thread-{n}" for n in range(5)])
    monkeypatch.setattr(usage_index, "_USAGE_BATCH_LEDGERS_COUNT", 2)
    store, read = ConversationStore(home / _TALKS).model_usage, usage_index._read_older_ledger

    def late(space, directory, names, stem, **kwargs):
        if stem != "thread-0" or seen:
            return read(space, directory, names, stem, **kwargs)
        seen.append(stem)
        assert store.summary(stem)["event_count"] == 4
        return usage_index._OlderLedger(stem, kept_files.OlderFiles(), [], [], [], DataCorruptionError("changed during switch"))

    monkeypatch.setattr(usage_index, "_read_older_ledger", late)
    assert len(list(store.take_over_older())) == 3 and seen
    assert _rows(home, "SELECT * FROM model_usage_source_issues") == []
    assert store.summary("thread-0")["event_count"] == 4


def test_the_one_who_read_it_well_keeps_his_ledger_when_the_other_could_not_read_it(homes, monkeypatch):
    """两个人同时要同一份账，一个没读成、先记下了，另一个读好了：好的那一份照样进库，不能当成别人已经接好。"""
    _gateway, _owners, main, _others = homes
    _old_ledgers(main, [f"thread-{n}" for n in range(3)])
    monkeypatch.setattr(usage_index, "_USAGE_BATCH_LEDGERS_COUNT", 1)
    talks = ConversationStore(main / _TALKS, initialize=False).model_usage
    assert talks.summary("thread-0")["event_count"] == 4  # 别的先记成“还没接”
    read, once = usage_index._read_older_ledger, []

    def read_and_be_overtaken(space, directory, names, stem, **how):
        ledger = read(space, directory, names, stem, **how)
        if not once:
            once.append(stem)
            with monkeypatch.context() as patch:
                patch.setattr(usage_index, "_iter_validated_stem_rows", lambda *_a, **_k: (_ for _ in ()).throw(DataCorruptionError("bad read")))
                with pytest.raises(DataCorruptionError):
                    ConversationStore(main / _TALKS, initialize=False).model_usage.summary(stem)
        return ledger

    monkeypatch.setattr(usage_index, "_read_older_ledger", read_and_be_overtaken)
    assert talks.summary("thread-1")["event_count"] == 4 and once == ["thread-1"]
    assert _rows(main, "SELECT stem, reason FROM model_usage_source_issues") == [("thread-2", "pending_adoption")]


@pytest.mark.parametrize("last", [False, True])
def test_a_note_about_a_ledger_that_went_away_does_not_stay(homes, monkeypatch, last):
    """还没轮到就进了回收站的会话：原件不在了，“还没接”那一笔也跟着销掉；别的都接完了也一样。"""
    home = homes[3][0]
    folder = _old_ledgers(home, [f"thread-{n}" for n in range(5)])
    monkeypatch.setattr(usage_index, "_USAGE_BATCH_LEDGERS_COUNT", 2)
    store = ConversationStore(home / _TALKS).model_usage
    waiting = "SELECT stem FROM model_usage_source_issues ORDER BY stem"
    assert store.summary("thread-1")["event_count"] == 4 and len(_rows(home, waiting)) == 4
    for path in folder.glob("*.jsonl") if last else (folder / "thread-3.jsonl",):
        path.unlink()
    if last:
        store.window_source_plan()
    else:
        assert len(list(store.take_over_older())) == 2
    assert _rows(home, waiting) == []


def test_who_speaks_first_takes_only_the_index_of_his_own_chat(homes, monkeypatch):
    _gateway, _owners, main, _others = homes
    folder = _old_dedupes(main, 7)
    own, writes, begin = folder / "thread-4.jsonl", [], kept_files.transaction
    listed, list_all = [], message_scan._iter_owner_legacy_dedupe_dbs

    def counted(*args, **kwargs):
        writes.append(args)
        return begin(*args, **kwargs)

    def listing(root):
        listed.append(root)
        return list_all(root)

    monkeypatch.setattr(kept_files, "transaction", counted)
    monkeypatch.setattr(message_scan, "_iter_owner_legacy_dedupe_dbs", listing)
    kept_heads = "SELECT source_json FROM message_dedupe_state WHERE kind='head' ORDER BY 1"
    assert message_scan.ensure_owner_message_dedupe(main, own) and len(writes) == 1
    assert _rows(main, kept_heads) == [("source 4",)] and len(list(folder.iterdir())) == 6
    assert message_scan.ensure_owner_message_dedupe(main, own) and len(writes) == 1  # 他那份已经在库里，不再写
    assert message_scan.ensure_owner_message_dedupe(main, folder / "thread-0.jsonl")
    assert listed == []  # 问答从头到尾没有翻过聊天文件夹
    monkeypatch.setattr(message_scan, "_DEDUPE_BATCH_COUNT", 2)
    assert len(list(message_scan.take_over_older_dedupes(main))) == 3
    assert _rows(main, kept_heads) == [(f"source {n}",) for n in range(7)] and not any(folder.iterdir())


def test_a_writer_waits_as_long_as_his_data_is_being_converted(tmp_path):
    """转一类可能超过数据库统一的等待上限：那时接着等；没有人在转，照样报忙。"""
    database, asked = kept_files.db_path_for_root(tmp_path, "user"), []

    def busy(_conn):
        asked.append(str(database) in kept_files._BEING_TAKEN_OVER)
        if len(asked) == 3:
            kept_files._BEING_TAKEN_OVER.discard(str(database))
        if len(asked) < 5:
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error

    with kept_files._taking_over(tmp_path, "user"), pytest.raises(sqlite3.OperationalError, match="locked"):
        kept_files._begin_when_taken_over(busy, None, database)
    assert asked == [True, True, True, False]


@pytest.mark.parametrize("kind", ["user_ws_wake_handled", "model_usage"])
def test_the_second_one_in_line_does_not_go_through_the_same_files_again(homes, monkeypatch, kind):
    """两条线程同时要同一类：前一条刚提交、旧文件还没收走，后一条就拿到了写权；它看一眼就走，不再逐份重对。"""
    _gateway, _owners, main, _others = homes
    made = _old_home(main, 40)
    usage, done, waiting, read = ConversationStore(main / _TALKS, initialize=False).model_usage, threading.Event(), threading.Event(), []
    go_away = kept_files.OlderFiles.go_away

    def slowly(older, root, scope, name, *args):  # 前一条的收尾停在半路：提交过了，还没记下“都看过了”
        if threading.current_thread() is first and kind in name:
            waiting.set()
            assert done.wait(20)
        return go_away(older, root, scope, name, *args)

    def take_over():
        if kind == "model_usage":
            return usage.summary("thread-3")["event_count"] == 4
        kept_files.take_over_family(main, FAMILIES[kind])
        return kept_files.read(next(iter(made))) == made[next(iter(made))]

    first = threading.Thread(target=take_over)
    monkeypatch.setattr(kept_files.OlderFiles, "go_away", slowly)
    first.start()
    assert waiting.wait(20)
    note = kept_files.OlderFiles.note_if_before
    monkeypatch.setattr(kept_files.OlderFiles, "read", lambda _older, path: read.append(path))
    monkeypatch.setattr(kept_files.OlderFiles, "note_if_before", lambda older, path, at: read.append(path) or note(older, path, at))
    try:
        assert take_over() and read == []
    finally:
        done.set()
        first.join(20)
    assert not first.is_alive()


def test_a_folder_swapped_for_a_link_is_not_followed_from_the_folder_beside_it(tmp_path):
    """收拾一叠旧文件时只重新打开最后一层：那一层换成了链接，照样不跟过去。"""
    base, outside = tmp_path / "home/owners/local/main/conversations", tmp_path / "outside"
    for folder in (base / "one", base / "two", outside):
        folder.mkdir(parents=True)
        (folder / "a.json").write_text(folder.name)
    older = kept_files.OlderFiles()
    with kept_files._one_folder_after_another():
        assert older.read(base / "one/a.json") == b"one"
        os.rename(base / "two", tmp_path / "moved")
        (base / "two").symlink_to(outside)
        with pytest.raises(kept_files.NoFollowPathError):
            older.read(base / "two/a.json")
    assert (outside / "a.json").read_text() == "outside"


def test_what_was_seen_is_kept_small_and_reads_like_a_dictionary():
    seen, plain = kept_files._SeenFiles(), {}
    for n in range(40):
        path, stamp = Path(f"/home/{n % 3}/file-{n}.json"), (1, 2**63 + n, n, -n)
        seen[path] = plain[path] = stamp
    del seen[Path("/home/0/file-3.json")], plain[Path("/home/0/file-3.json")]
    assert dict(seen.items()) == plain and len(seen) == 39 and Path("/home/1/file-1.json") in seen
    assert seen.get(Path("/home/9/none.json")) is None
