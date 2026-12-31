"""模型调用的轮次明细先排在本人的运行库里，攒够一组才写冷段；谁来看都看得到刚结束的那一轮。"""

import logging
import os
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.observability import (
    message_stage_timeline,
    task_call_retention,
    waiting_rounds,
)
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest
from agent_py_agent.cli import kept_export

KEPT_VIEW = False
SEGMENTS = "data/telemetry/task_calls_segments"


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/alice"])
def home(request, tmp_path):
    folder = tmp_path / request.param
    folder.mkdir(parents=True, mode=0o700)
    with kept_files.writable_process_scope(True):
        # 第一轮直接成段：库由它建好，后面的才有地方排队。
        TaskCallInspector(folder, owner_id="o1").append_round("first", _round("first", 0), create_if_missing=True)
        yield folder
        kept_files.close_connections(folder)


def _round(task, number, **more):
    return {"round_id": f"{task}-{number}", "run_id": f"run-{task}", "root_run_id": f"run-{task}", "thread_id": "t1",
            "model": "m", "backend": "echo", "status": "finished", "started_at": 1000.0 + number, "duration_ms": 5.0,
            "prompt_tokens": 100 + number, "completion_tokens": 7, "cached_tokens": 40, **more}


def _inspector(home):
    return TaskCallInspector(home, owner_id="o1")


def _waiting(home):
    with sqlite3.connect(runtime_db_path(home)) as conn:
        return conn.execute("SELECT count(*) FROM telemetry_rounds_waiting").fetchone()[0]


def _rounds(home, task):
    return [row["round_id"] for row in _inspector(home).get_task_call_page(task)["rounds"]]


@pytest.mark.parametrize("look", ["page", "detail", "list", "timeline"])
def test_a_round_waits_and_every_way_of_looking_finds_it(home, look):
    _inspector(home).note_round("ask-1", _round("ask-1", 1))
    assert _waiting(home) == 1
    if look == "page":
        assert _rounds(home, "ask-1") == ["ask-1-1"]
    elif look == "detail":
        assert _inspector(home).get_task_call_detail("ask-1")["token_usage"]["prompt_tokens"] == 101
    elif look == "list":
        assert {row["task_id"] for row in _inspector(home).list_task_calls()} == {"first", "ask-1"}
    else:
        rows, _summary, _coverage = message_stage_timeline._round_source(home, "ask-1", summary_only=False, owner_id="o1")
        assert [row["round_id"] for _seq, row in rows] == ["ask-1-1"]
    assert _waiting(home) == 0


def test_a_group_of_questions_shares_one_write_of_the_segment(home, monkeypatch):
    flushed, real = [], os.fsync
    group = range(1, waiting_rounds._GROUP_ROUNDS_COUNT + 1)
    monkeypatch.setattr(task_call_retention.os, "fsync", lambda fd: flushed.append(fd) or real(fd))
    for number in group:
        assert not flushed, "没攒够一组之前，不碰段文件"
        _inspector(home).note_round(f"ask-{number}", _round(f"ask-{number}", 1))
    assert _waiting(home) == 0 and len(flushed) == 1
    assert all(_rounds(home, f"ask-{number}") == [f"ask-{number}-1"] for number in group)


def test_loose_files_of_the_older_version_are_looked_for_once_per_step(home, monkeypatch):
    looks, real = [], task_call_retention.open_readonly_file_beneath
    monkeypatch.setattr(task_call_retention, "open_readonly_file_beneath",
                        lambda root, parts: looks.append(parts) or real(root, parts))
    for number in range(1, 4):
        _inspector(home).note_round(f"ask-{number}", _round(f"ask-{number}", 1))
    with step_looks.one_step():
        waiting_rounds.take(home)
    assert _waiting(home) == 0
    assert [parts for parts in looks if "task_calls" in parts] == []
    # 旧版留下的文件夹还在，就照旧一个一个认真看。
    (home / "data/telemetry/task_calls").mkdir(mode=0o700)
    _inspector(home).note_round("ask-4", _round("ask-4", 1))
    with step_looks.one_step():
        waiting_rounds.take(home)
    assert [parts for parts in looks if "task_calls" in parts]
    assert _rounds(home, "ask-4") == ["ask-4-1"]


def test_waiting_rounds_end_up_exactly_like_rounds_written_at_once(home):
    rounds = [_round("same", number, purpose="main" if number % 2 else "summary") for number in range(1, 6)]
    for data in rounds:
        _inspector(home).note_round("same", data)
    waited = _inspector(home).get_task_call_detail("same")
    for data in rounds:
        _inspector(home).append_round("same2", {**data, "round_id": data["round_id"].replace("same", "same2")},
                                      create_if_missing=True)
    direct = _inspector(home).get_task_call_detail("same2")
    assert [row["round_id"] for row in waited["rounds"]] == [f"same-{number}" for number in range(1, 6)]
    for key in ("token_usage", "owner_id", "thread_id", "root_run_id", "started_at", "status", "trigger_kind"):
        assert waited[key] == direct[key], key
    assert [{**row, "round_id": ""} for row in waited["rounds"]] == [{**row, "round_id": ""} for row in direct["rounds"]]


def test_a_task_whose_rounds_cannot_be_kept_does_not_hold_the_others(home, monkeypatch, caplog):
    for task in ("ask-1", "ask-2", "ask-3"):
        _inspector(home).note_round(task, _round(task, 1))
    real = task_call_retention._add_round

    def retired(owner, db, row, *args, **kwargs):
        real(owner, db, row, *args, **kwargs)
        if row["task_id"] == "ask-2":
            raise ValueError("TASK_PACK_ROUNDS_RETIRED")

    monkeypatch.setattr(task_call_retention, "_add_round", retired)
    with caplog.at_level(logging.WARNING, logger=waiting_rounds.__name__):
        assert _rounds(home, "ask-1") == ["ask-1-1"] and _rounds(home, "ask-3") == ["ask-3-1"]
    assert "TASK_ROUNDS_NOT_KEPT task=ask-2" in caplog.text
    assert _inspector(home).get_task_call_page("ask-2")["task"] is None and _waiting(home) == 0


def test_a_full_task_keeps_what_it_has_and_says_so(home, monkeypatch):
    for number in (1, 2, 3):
        _inspector(home).note_round("ask-1", _round("ask-1", number))
    monkeypatch.setattr(task_call_retention, "TELEMETRY_TOTAL_MAX_BYTES", 900)
    page = _inspector(home).get_task_call_page("ask-1")
    assert [row["round_id"] for row in page["rounds"]] == ["ask-1-1", "ask-1-2"]
    assert _waiting(home) == 0 and _inspector(home)._read("ask-1")["_rounds"]["capacity_limited"] is True


def test_an_unreadable_row_is_dropped_alone(home, caplog):
    for number in (1, 2, 3):
        _inspector(home).note_round(f"ask-{number}", _round(f"ask-{number}", 1))
    with sqlite3.connect(runtime_db_path(home)) as conn:
        conn.execute("UPDATE telemetry_rounds_waiting SET body=? WHERE task_id='ask-2'", (b"{broken",))
    with caplog.at_level(logging.WARNING, logger=waiting_rounds.__name__):
        assert _rounds(home, "ask-1") == ["ask-1-1"] and _rounds(home, "ask-3") == ["ask-3-1"]
    assert _waiting(home) == 0 and "TASK_ROUND_UNREADABLE task=ask-2" in caplog.text


def test_killed_before_the_commit_the_whole_group_comes_again_once(home, monkeypatch):
    for number in (1, 2, 3):
        _inspector(home).note_round(f"ask-{number}", _round(f"ask-{number}", 1))
    real = task_call_retention._RuntimeSegmentWrite.flush

    def killed(self):
        real(self)
        raise OSError("killed after the segment reached the disk")

    with monkeypatch.context() as patch:
        patch.setattr(task_call_retention._RuntimeSegmentWrite, "flush", killed)
        assert _inspector(home).get_task_call_page("ask-1")["task"] is None, "收不进去时照看已有的"
    assert _waiting(home) == 3
    assert [_rounds(home, f"ask-{number}") for number in (1, 2, 3)] == [["ask-1-1"], ["ask-2-1"], ["ask-3-1"]]
    segment, = (home / SEGMENTS).iterdir()
    assert segment.read_bytes().count(b'"ask-1-1"') <= 1, "没登记的尾巴被切掉重写，不会留两份"


def test_the_way_back_carries_the_waiting_rounds(home):
    _inspector(home).note_round("ask-1", _round("ask-1", 1))
    exports = {tables[0]: export for tables, export in kept_export.person_table_exports()}
    assert list(exports).index("telemetry_rounds_waiting") < list(exports).index("telemetry_segments")
    exports["telemetry_rounds_waiting"](home)
    old_index, = exports["telemetry_segments"](home)
    with sqlite3.connect(old_index) as conn:
        assert {row[0] for row in conn.execute("SELECT task_id FROM task_calls_v2")} == {"first", "ask-1"}
    assert _waiting(home) == 0


def test_the_daily_maintenance_takes_what_still_waits(home):
    _inspector(home).note_round("ask-1", _round("ask-1", 1))
    request = StorageLaneRequest(
        "task_call_telemetry", SimpleNamespace(owner_home_dir=home, retention_policy_json=home / "retention.json"),
        2000.0, {}, StorageLaneBudget(None, 1 << 20, None), False, False, None, None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(task_call_retention, "_policy", lambda *_args: (
            SimpleNamespace(maintenance_enabled=True, legal_hold=False, legal_hold_task_ids=(), audit_days=0), 0))
        task_call_retention.maintain_task_call_telemetry_lane(request)
    assert _waiting(home) == 0


def test_a_process_that_only_looks_changes_nothing(home):
    _inspector(home).note_round("ask-1", _round("ask-1", 1))
    with kept_files.writable_process_scope(False):
        assert _inspector(home).get_task_call_page("first")["task"] is not None
    assert _waiting(home) == 1


def test_a_command_that_only_looks_still_shows_the_newest_rounds(home):
    _inspector(home).append_round("ask-1", _round("ask-1", 1), create_if_missing=True)
    for task, number in (("ask-1", 2), ("ask-2", 3)):
        _inspector(home).note_round(task, _round(task, number))

    def shown(task, *, summary_only=False):
        rows, summary, coverage = message_stage_timeline._round_source(home, task, summary_only=summary_only, owner_id="o1")
        return [(place, row["round_id"]) for place, row in rows], summary.get("model_rounds"), coverage

    with kept_files.writable_process_scope(False):
        assert shown("ask-1") == ([(1, "ask-1-1"), (2, "ask-1-2")], 2, "")
        assert shown("ask-2") == ([(1, "ask-2-3")], 1, "")
        assert shown("ask-1", summary_only=True) == ([], 2, "")
        assert shown("ask-3") == ([], None, "missing")
    assert _waiting(home) == 2


def test_a_home_without_a_database_is_written_directly(tmp_path):
    folder = tmp_path / "somewhere"
    folder.mkdir(mode=0o700)
    TaskCallInspector(folder).note_round("ask-1", _round("ask-1", 1))
    assert [row["round_id"] for row in TaskCallInspector(folder).get_task_call_page("ask-1")["rounds"]] == ["ask-1-1"]
