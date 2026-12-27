"""一个人的运行库坏了：能读的都留下，服务照常启动，坏掉之前没做完的事是“结果未知”，不会自动再做一遍。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    _requeue_dead_running,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.runtime_db import salvage
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.tests import test_scheduled_round_after_sudden_death as lives
from agent_py_agent.tests.test_rdb_w3_runtime_db_salvage import _damaged_copy
from agent_py_agent.tests.test_subagent_coordination import _manager

KEPT_VIEW = False  # 这里看的是库文件本身，测试不能替它把库打开
BIG = json.dumps({"text": "够长，一页放不下几行" * 40}, ensure_ascii=False)


def _worked_on(path, *, operations=60):
    """一户真实写法的运行库：一轮跑完了，另一轮的工具刚做完还没收口，进程就没了。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(path)
    done = repo.record_run_creation(owner_id="local/main", run_id="done", role="main", conversation_task_id="task-done", thread_id="t")
    cut = repo.record_run_creation(owner_id="local/main", run_id="cut", role="main", conversation_task_id="task-cut", thread_id="t")
    with closing(sqlite3.connect(path)) as conn:
        for number in range(operations):
            row = done if number < operations - 1 else cut
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,"
                "operation_type,status,handler_started_at,settled_at,outcome_json,created_at,updated_at) "
                "VALUES(?,?,?,1,?,'send_mail','SUCCEEDED',?,?,?,?,?)",
                (f"op-{number:04d}", row["agent_run_id"], row["attempt_id"], number, 100 + number, 101 + number, BIG, 100 + number, 101 + number))
        conn.execute("UPDATE agent_attempts SET status='done',ended_at=200 WHERE attempt_id=?", (done["attempt_id"],))
        conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id=?", (done["agent_run_id"],))
        conn.execute("UPDATE agent_attempts SET metadata_json='{\"runner_pid\": 999999999}' WHERE attempt_id=?", (cut["attempt_id"],))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return done, cut


def _break(path, how):
    data = path.read_bytes()
    if how == "empty":
        path.write_bytes(b"")
    elif how == "half":
        path.write_bytes(data[:len(data) // 2])
    elif how == "random":
        path.write_bytes(bytes((i * 37 + 11) % 256 for i in range(len(data))))
    else:
        path.write_bytes(_damaged_copy(path, path.with_name("copy.db"), table=how, tail=True).read_bytes())
        path.with_name("copy.db").unlink()


@pytest.mark.parametrize(("how", "tasks"), [("half", 2), ("random", 0)])
def test_opening_a_damaged_runtime_db_goes_on_with_what_is_readable(tmp_path, caplog, how, tasks):
    db = tmp_path / "runtime.db"
    _worked_on(db, operations=1200)
    _break(db, how)
    broken = db.read_bytes()
    with caplog.at_level(logging.WARNING, logger=salvage.__name__):
        repo = RuntimeRepository(db)
    kept_as = repo.records_lost()
    assert repo.records_since() > 0 and db.with_name(kept_as).read_bytes() == broken
    assert [row for row in caplog.records if kept_as in row.getMessage() and "RUNTIME_DB_RECORDS_LOST" in row.getMessage()]
    with repo._runtime_connection() as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == tasks


@pytest.mark.parametrize(("was", "now"), [
    (b"workspace_bindings (", b"workspace_bindings -"),  # 这张表的定义读不懂，目录里排在它后面的也都装不上
    (b"delegation_id TEXT PRIMARY KEY", b"\xc4elegation_id TEXT PRIMARY KEY"),  # 列名里有不是 UTF-8 的字节
    (b"workspace_bindings (", b"workspace_bindings \xc4"),  # SQLite 的报错里自己也带着坏字节
])
def test_a_damaged_directory_page_does_not_keep_the_person_out(tmp_path, was, now):
    _worked_on(tmp_path / "healthy.db")
    healthy = (tmp_path / "healthy.db").read_bytes()
    assert was in healthy
    broken = healthy.replace(was, now)[:-4096]
    db = tmp_path / "person" / "runtime.db"  # 这个进程没有打开过的路径，目录要重新读
    db.parent.mkdir()
    db.write_bytes(broken)
    repo = RuntimeRepository(db)
    assert repo.record_run_creation(owner_id="local/main", run_id="next", role="main", conversation_task_id="task-next", thread_id="t")
    assert broken in [kept.read_bytes() for kept in db.parent.glob("runtime.db.damaged-*")]


def test_a_bad_page_met_while_running_costs_that_request_only(tmp_path):
    db = tmp_path / "runtime.db"
    _done, cut = _worked_on(db)
    _break(db, "tool_operations")
    repo = RuntimeRepository(db)
    with pytest.raises(sqlite3.DatabaseError) as met:
        repo.attempt_has_uncertain_operation_effects(cut["attempt_id"])
    assert met.value.runtime_db_recovery["status"] == "recovered"
    assert repo.records_lost() and repo.attempt_has_uncertain_operation_effects(cut["attempt_id"]) is False
    assert [row["operation_type"] for row in repo.unsettled_attempt_operations(cut["attempt_id"])] == ["lost_records"]


def test_one_bad_page_costs_only_that_page(tmp_path):
    db = tmp_path / "runtime.db"
    _worked_on(db, operations=200)
    _break(db, "tool_operations")
    receipt = salvage.salvage_runtime_db(db, tmp_path / "out/runtime.db").to_dict()["tables"]["tool_operations"]
    assert receipt["error"] and receipt["copied"] >= 180


def test_a_full_disk_is_not_taken_for_lost_records(tmp_path, monkeypatch):
    db = tmp_path / "runtime.db"
    _worked_on(db)
    _break(db, "tool_operations")
    before, identity = db.read_bytes(), runtime_db_identity(db)

    def full(conn, table):
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_FULL, "SQLITE_FULL"
        raise error

    monkeypatch.setattr(salvage, "_columns", full)
    report = salvage.recover_runtime_database(db, expected_identity=identity)
    assert report["status"] == "deferred", report
    assert db.read_bytes() == before and runtime_db_identity(db) == identity


def test_a_disk_that_reads_badly_during_the_repair_loses_no_more_than_the_damage(tmp_path, monkeypatch):
    """SQLite 把磁盘读错也报成库坏了。备份抄好以后源库读不出来，不能算成这个人的记录全丢了。"""
    db = tmp_path / "runtime.db"
    _worked_on(db)
    _break(db, "tool_operations")
    expected = salvage.salvage_runtime_db(db, tmp_path / "calm/runtime.db").to_dict()["tables"]
    copied, original = [], salvage._copy_backup

    def copy_then_the_disk_fails(source, backup):
        original(source, backup)
        info = source.stat()
        source.write_bytes(b"\0" * info.st_size)
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
        copied.append(backup)

    monkeypatch.setattr(salvage, "_copy_backup", copy_then_the_disk_fails)
    report = salvage.recover_runtime_database(db, expected_identity=runtime_db_identity(db))
    assert copied and report["status"] == "recovered" and report["receipt"]["tables"] == expected, report
    assert expected["tasks"]["copied"] == 2


@pytest.mark.parametrize("killed", [False, True])
def test_repairs_that_do_not_finish_do_not_fill_the_disk(tmp_path, monkeypatch, killed):
    """磁盘不够放两份副本时，每次打开都重来一遍：没做成的那次不能留下副本，被强杀留下的由下一次收走。"""
    db = tmp_path / "runtime.db"
    _worked_on(db)
    _break(db, "tool_operations")
    identity, copies = runtime_db_identity(db), lambda: list(tmp_path.glob("runtime.db.damaged-*[0-9a-f]"))

    def disk_full(_source, target, **_options):
        target.write_bytes(b"half a candidate")
        if killed:
            raise KeyboardInterrupt
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(salvage, "salvage_runtime_db", disk_full)
        files = []
        for _ in range(4):
            if killed:
                with pytest.raises(KeyboardInterrupt):
                    salvage.recover_runtime_database(db, expected_identity=identity)
            else:
                assert salvage.recover_runtime_database(db, expected_identity=identity)["status"] == "deferred"
            files.append(len(list(tmp_path.iterdir())))
        assert len(copies()) == len(list(tmp_path.glob("runtime.db.salvage-*[0-9a-f]"))) == killed
        assert files[1:] == [files[1]] * 3, "一直做不成时，文件也不能越积越多"
    assert salvage.recover_runtime_database(db, expected_identity=identity)["status"] == "recovered"
    assert len(copies()) == 1


def test_a_refusal_left_by_the_older_version_does_not_block_the_next_start(tmp_path):
    db = tmp_path / "runtime.db"
    _worked_on(db, operations=1200)
    _break(db, "half")
    old = {"schema": "runtime_db_salvage.v1", "phase": "requires_recovery", "identity": list(runtime_db_identity(db)),
           "backup": "runtime.db.damaged-old", "candidate": "runtime.db.salvage-old", "reason": "runtime_db_core_copy_unverified",
           "error": {"exception_type": "ValueError"}}
    db.with_name("runtime.db.salvage-request").write_text(json.dumps(old), encoding="utf-8")
    db.with_name("runtime.db.damaged-old").write_bytes(b"x")
    db.with_name("runtime.db.salvage-old").write_bytes(b"x")
    assert salvage.heal_runtime_db_at_startup(db).tables["tasks"]["copied"] == 2
    assert RuntimeRepository(db).records_lost()
    assert not db.with_name("runtime.db.salvage-request").exists() and not db.with_name("runtime.db.salvage-old").exists()


def test_open_work_with_lost_operation_rows_is_unknown_until_the_person_speaks(tmp_path):
    db = tmp_path / "runtime.db"
    done, cut = _worked_on(db)
    _break(db, "tool_operations")
    report = salvage.recover_runtime_database(db, expected_identity=runtime_db_identity(db))
    assert report["status"] == "recovered", report
    repo = RuntimeRepository(db)
    result = repo.recover_recorded_active_turn_attempt(task_id="task-cut", run_id="cut", operator="test", recorded_operation_facts={})
    assert result["reason"] == "operation_outcome_uncertain", result
    assert repo.main_agent_recovery_block_for_task("task-cut")["reason"]
    assert repo.main_agent_recovery_block_for_task("task-done") is None
    # 本人再说一句话时沿原来的入口接手，之后照常继续。
    assert repo.recover_attempt_unknown(cut["attempt_id"], operator="foreground-user-turn", effect_disposition="abandoned")["recovered"]


def _lost_everything(path):
    done, cut = _worked_on(path)
    _break(path, "random")
    assert salvage.recover_runtime_database(path, expected_identity=runtime_db_identity(path))["status"] == "recovered"
    return RuntimeRepository(path), cut


def test_a_lost_execution_is_registered_as_unknown_once_and_never_hides_newer_work(tmp_path):
    repo, cut = _lost_everything(tmp_path / "runtime.db")
    since = repo.records_since()
    binding = {"task_id": "task-cut", "run_id": "cut", "agent_run_id": cut["agent_run_id"], "attempt_id": cut["attempt_id"]}
    assert repo.main_agent_recovery_block_for_task("task-cut") is None
    assert repo.register_lost_attempt(binding, started_at=since - 60, owner_id="local/main", thread_id="t") is True
    assert repo.main_agent_recovery_block_for_task("task-cut")["reason"] == "unknown_run_status"
    assert repo.register_lost_attempt(binding, started_at=since - 60, owner_id="local/main", thread_id="t") is False
    # 新账开始以后的执行查不到，是正常清理掉的旧记录，不能把人挡住。
    late = {**binding, "task_id": "late", "run_id": "late", "agent_run_id": "ar-late", "attempt_id": "at-late"}
    assert repo.register_lost_attempt(late, started_at=since + 60, owner_id="local/main", thread_id="t") is False
    # 本人已经接着说过话，再补登旧执行也不会又挡住他。
    repo.record_run_creation(owner_id="local/main", run_id="again", role="main", conversation_task_id="task-2", thread_id="t")
    second = {**binding, "task_id": "task-2", "run_id": "old", "agent_run_id": "ar-2", "attempt_id": "at-2"}
    assert repo.register_lost_attempt(second, started_at=since - 60, owner_id="local/main", thread_id="t") is True
    assert repo.main_agent_recovery_block_for_task("task-2") is None


def test_the_person_is_told_once_where_he_speaks_next(tmp_path):
    repo, _cut = _lost_everything(tmp_path / "runtime.db")
    store = ConversationStore(tmp_path / "conversations")
    first, second = (store.threads.create(owner_id="local/main", title=name) for name in ("a", "b"))
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo), conversation_store=store)
    kept_as = repo.records_lost()
    for thread in (first, second):
        request_execution._queue_records_lost_notice(agent, store, thread.thread_id)
    told = store.threads.load(first.thread_id).pending_host_notices
    assert [row["text"] for row in told] == [
        f"你的运行记录文件坏了，已经另存为 {kept_as}；坏掉之前没做完的事不会自动重做，需要的话再说一遍。"]
    assert store.threads.load(second.thread_id).pending_host_notices == ()


@pytest.mark.parametrize("how", ["empty", "random"])
def test_a_scheduled_round_cut_off_before_the_loss_is_not_done_again(tmp_path, how):
    lives._die(tmp_path, "tool_done")
    mail = tmp_path / "owners/local/main/mail.txt"
    mail.write_text("收件人已经处理\n", encoding="utf-8")
    _break(tmp_path / "owners/local/main/runtime.db", how)
    case = lives._open(tmp_path, "下一轮照常。")
    lives._run(case, 1_100, 1_140)
    assert case.model.seen == [] and mail.read_text(encoding="utf-8") == "收件人已经处理\n"
    assert lives._rounds(case)[1_000]["status"] == "unknown"
    lives._run(case, 1_600)
    later = lives._rounds(case)[1_600]
    # 会话和执行记录在同一个库里：整个库一页都读不出来时，这个会话也没了。以后的轮次照常到点，写明原因，不往不认识的地方发。
    assert (later["status"], later["error_code"]) == ("failed", "SCHEDULER_THREAD_UNAVAILABLE") and lives._sent(case) == []


def _background_life(root):
    case = lives._open(Path(root), lives._write(root), "die")
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "open-1"})
    case.store.tasks.bind({"task_id": "task-bg", "thread_id": thread.thread_id, "goal": "寄信", "status": "active"})
    case.store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "test", "root_task_id": "task-bg"})
    case.scheduler.tick()


@pytest.mark.parametrize("lost", ["", "empty", "random"])
def test_a_background_task_cut_off_before_the_loss_waits_for_the_person(tmp_path, lost):
    code = "import sys; from agent_py_agent.tests.test_runtime_db_loss_never_repeats import _background_life; _background_life(sys.argv[1])"
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    ended = subprocess.run([sys.executable, *flags, "-B", "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=55)
    assert ended.returncode == 9, ended.stdout + ended.stderr
    mail = tmp_path / "owners/local/main/mail.txt"
    assert mail.read_text(encoding="utf-8") == "第一封\n"
    db = tmp_path / "owners/local/main/runtime.db"
    if lost:
        _break(db, lost)
    case = lives._open(tmp_path, lives.ANSWER)
    for later in (200, 260, 320):  # 前一个进程的租约到期以后
        case.scheduler.tick(now=time.time() + later)
    if not lost:
        assert len(case.model.seen) == 1 and not case.store.wakes.pending(), "记录都在就照常接着做完"
        return
    # 唤醒和执行记录在同一个库里：整个库没了，也就没有什么会自己再来一遍，等本人说话。
    assert case.model.seen == [] and mail.read_text(encoding="utf-8") == "第一封\n"
    assert RuntimeRepository(db).records_since() > 0


@pytest.mark.parametrize("lost", [False, True])
def test_a_child_cut_off_before_the_loss_is_handed_back_not_rerun(tmp_path, lost):
    manager = _manager(tmp_path)
    task = manager.create_run(goal="寄信")
    stale = manager.lifecycle.prepare_runner_attempt(task.id)
    db = Path(manager.runtime_db.db_path)
    if lost:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        _break(db, "empty")
    assert _requeue_dead_running(manager, stale, task.id, reason="process_missing") is lost
    after = manager.load(task.id)
    if lost:
        assert after.status == "FAILED" and "结果未知" in after.runner_last_error
    else:
        assert after.status == "RUNNING"


def test_readable_rows_between_bad_pages_survive_with_receipts_and_original_event_numbers(tmp_path):
    db, target = tmp_path / "runtime.db", tmp_path / "saved/runtime.db"
    _worked_on(db, operations=2600)
    with closing(sqlite3.connect(db)) as conn:
        conn.executemany("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at) "
                         "VALUES(?,'answer','a','r',?,?)", ((f"event-{i}", f"event payload {i:05d} " + BIG, i) for i in range(2600)))
        conn.executemany("INSERT INTO tok_turns VALUES('root','session',?,?,'7',?)",
                         ((i, f"turn-{i}", f"usage payload {i:05d} " + "x" * 270) for i in range(2600)))
        conn.executemany("UPDATE tool_operations SET outcome_json=? WHERE rowid=?",
                         ((f"tool payload {i:05d} " + BIG, i) for i in range(1, 2601)))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        last = conn.execute("SELECT MAX(seq) FROM runtime_events").fetchone()[0]
        usage = set(conn.execute("SELECT * FROM tok_turns"))
        page = conn.execute("PRAGMA page_size").fetchone()[0]
    data = bytearray(db.read_bytes())
    for kind in ("tool", "event", "usage"):
        for i in (500, 1900):
            start = data.index(f"{kind} payload {i:05d} ".encode()) // page * page
            assert data[start] in (10, 13)
            data[start:start + page] = bytes(page)
    db.write_bytes(data)
    expected = {}
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        for table, key in (("tool_operations", "rowid=?"), ("runtime_events", "rowid=?"),
                           ("tok_turns", "root_key='root' AND session_id='session' AND ordinal=?")):
            expected[table] = set()
            for n in range(last + 1):
                try:
                    row = conn.execute(f"SELECT * FROM {table} WHERE {key}", (n,)).fetchone()
                except sqlite3.DatabaseError as error:
                    assert (error.sqlite_errorcode & 255) == sqlite3.SQLITE_CORRUPT
                    continue
                if row:
                    expected[table].add(row)
            assert 2500 < len(expected[table]) < (last if table == "runtime_events" else 2600)

    receipt = salvage.salvage_runtime_db(db, target)
    with closing(sqlite3.connect(target)) as conn:
        for table, wanted in expected.items():
            got = set(conn.execute(f"SELECT * FROM {table}"))
            if table == "tok_turns":
                # 主键单查要经过坏子页时，顺序读还可能取到父页上的相邻记录。
                assert wanted <= got < usage
            else:
                assert got == wanted
            if table == "runtime_events":
                assert receipt.events_error and receipt.events_last_seq == last and receipt.events_copied == len(wanted)
            else:
                row = receipt.tables[table]
                assert row["source_rows"] in (None, 2600) and row["error"] and row["copied"] == len(got)


def test_damaged_column_name_preserves_the_operation_body(tmp_path):
    db = tmp_path / "runtime.db"
    _worked_on(db, operations=1200)
    data = db.read_bytes()
    pos = data.index(b"outcome_json ", data.index(b"CREATE TABLE tool_operations"))
    db.write_bytes(data[:pos] + b"\xff" + data[pos + 1:])
    target = tmp_path / "saved/runtime.db"
    receipt = salvage.salvage_runtime_db(db, target)
    assert receipt.tables["tool_operations"]["copied"] == 1200
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT count(*) FROM tool_operations WHERE outcome_json=?", (BIG,)).fetchone() == (1200,)


def test_invalid_operation_text_survives_quick_check_but_cannot_block_the_next_open(tmp_path):
    db = tmp_path / "runtime.db"
    _, cut = _worked_on(db, operations=1200)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE tool_operations SET outcome_json=CAST(x'ff' AS TEXT) WHERE rowid=700")
        conn.commit()
        assert conn.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
    repo = RuntimeRepository(db)
    with pytest.raises(sqlite3.DatabaseError) as met, repo._runtime_connection() as conn:
        conn.execute("SELECT * FROM tool_operations").fetchall()
    assert met.value.runtime_db_recovery["status"] == "recovered"
    repo = RuntimeRepository(db)
    with repo._runtime_connection() as conn:
        good = conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_type='send_mail'").fetchall()
        assert len(good) == 1199 and all(row[0] == BIG for row in good)
    assert repo.records_lost()
    assert [row["operation_type"] for row in repo.unsettled_attempt_operations(cut["attempt_id"])] == ["lost_records"]


def test_a_misplaced_page_cannot_turn_tool_operations_into_other_receipts(tmp_path):
    db, target = tmp_path / "runtime.db", tmp_path / "saved/runtime.db"
    _worked_on(db, operations=1200)
    with closing(sqlite3.connect(db)) as conn:
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        roots = dict(conn.execute("SELECT name,rootpage FROM sqlite_master WHERE type='table'"))
        last = conn.execute("SELECT max(seq) FROM runtime_events").fetchone()[0]
        conn.execute("UPDATE runtime_events SET created_at='错位的文本' WHERE seq=?", (last,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    with db.open("r+b") as stream:
        stream.seek((roots["tool_operations"] - 1) * size)
        page = stream.read(size)
        stream.seek((roots["memory_feedback_receipts"] - 1) * size)
        stream.write(page)
    result = salvage.salvage_runtime_db(db, target)
    assert result.tables["tool_operations"]["copied"] == 1200
    misplaced = result.tables["memory_feedback_receipts"]
    assert misplaced["error"] and misplaced["copied"] == 0
    assert result.events_error and result.events_last_seq == last - 1
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='runtime_events'").fetchone() == (last,)
