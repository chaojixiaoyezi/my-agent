"""后台一步跑到一半网关被强杀：重启后账上说得清的自己接着做完，说不清的留着等本人，不重复做。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import killed_turns
from agent_py_agent.agent.conversation.goal_runtime import raise_goal_continuation_wake
from agent_py_agent.agent.conversation.runtime import killed_step_carry
from agent_py_agent.cli.gateway_loops import (
    _check_what_the_last_process_left,
    _cleanup_runtime_repositories,
)
from agent_py_agent.cli.gateway_process import _recover_gateway_stale_attempts
from agent_py_agent.tests import test_scheduled_round_after_sudden_death as lives

FINISHED = "subagent_runner_finished"
GOAL = "thread_goal_continue"


_CLOSING = {"task_closed": ("tasks", "update_status", lambda request: request["status"] == "completed"),
            "answer_kept": ("wakes", "cache_delivery", lambda _wake: True),
            "answer_in_the_conversation": ("messages", "append_once", lambda request: request["role"] == "assistant")}


def _die_after(case, part, name, this_one):
    """这一步说完话以后，正好在做完某一件收尾的事时断电。"""
    owner = getattr(case.store, part)
    original = getattr(owner, name)

    def last(request, *args, **kwargs):
        result = original(request, *args, **kwargs)
        if this_one(request):
            os._exit(9)
        return result

    setattr(owner, name, last)


def _first_life(root, moment, reason):
    case = lives._open(Path(root), *(("die",) if moment == "thinking" else (lives.ANSWER,) if moment in _CLOSING
                                     else (lives._write(root), "die")))
    if moment == "tool_running":
        case.agent.tools.tools["write_file"].execute = lambda *_args, **_kwargs: os._exit(9)
    if moment in _CLOSING:
        _die_after(case, *_CLOSING[moment])
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "open-1"})
    case.store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "寄信", "channel": "feishu",
                                "metadata": {"conversation_request_id": "task-bg"}})
    case.store.tasks.bind({"task_id": "task-bg", "thread_id": thread.thread_id, "goal": "寄信", "status": "active"})
    if reason == GOAL:
        raise_goal_continuation_wake(case.store, case.store.goals.create(
            {"thread_id": thread.thread_id, "task_id": "task-bg", "objective": "寄信"}))
    else:
        case.store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": reason, "root_task_id": "task-bg",
                                       "metadata": {"conversation_request_id": "task-bg"}})
    case.scheduler.tick()


def _die(root, moment, reason):
    code = "import sys; from agent_py_agent.tests.test_killed_background_turn import _first_life; _first_life(*sys.argv[1:])"
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    ended = subprocess.run([sys.executable, *flags, "-B", "-c", code, str(root), moment, reason],
                           capture_output=True, text=True, timeout=55)
    assert ended.returncode == 9, ended.stdout + ended.stderr


def _later(case):
    for later in (5, 40, 80):  # 被打断的那一次按原规则退避 30 秒。
        case.scheduler.tick(now=time.time() + later)


@pytest.mark.parametrize("clean", [lambda agent: _cleanup_runtime_repositories([agent]), _recover_gateway_stale_attempts],
                         ids=["maintenance", "startup"])
@pytest.mark.parametrize("moment, reason", [("thinking", "test"), ("tool_done", FINISHED)])
def test_a_killed_background_step_is_done_after_the_start(tmp_path, clean, moment, reason):
    _die(tmp_path, moment, reason)
    case = lives._open(tmp_path, lives.ANSWER)
    clean(case.agent)
    _later(case)
    assert len(case.model.seen) == 1 and not case.store.wakes.pending()
    if moment == "tool_done":
        assert "mail.txt" in case.model.seen[0], "做完的工具要让接着做的这一步看得到"
        assert (tmp_path / "owners/local/main/mail.txt").read_text(encoding="utf-8") == "第一封\n"


@pytest.mark.parametrize("moment", list(_CLOSING))
def test_a_step_killed_while_closing_still_gives_its_answer_once(tmp_path, moment):
    _die(tmp_path, moment, FINISHED)
    case = lives._open(tmp_path, "重新汇总一遍")
    _check_what_the_last_process_left(case.agent)
    _later(case)
    thread = case.store.tasks.load("task-bg").thread_id
    said = [message.content for message in case.store.messages.recent(thread) if message.role == "assistant" and message.content]
    assert said == ["重新汇总一遍" if moment == "task_closed" else lives.ANSWER]
    assert len(case.model.seen) == (moment == "task_closed") and not case.store.wakes.pending()
    assert case.store.tasks.load("task-bg").status == "completed"


def test_a_step_that_might_be_done_twice_waits_for_the_person(tmp_path):
    _die(tmp_path, "tool_running", FINISHED)
    case = lives._open(tmp_path, lives.ANSWER)
    _cleanup_runtime_repositories([case.agent])
    _later(case)
    assert case.model.seen == [] and case.store.wakes.pending()
    assert case.agent.subagents.runtime_db.main_agent_recovery_block_for_task("task-bg")["reason"] == "unknown_run_status"


@pytest.mark.parametrize("reason", [FINISHED, "test"])
@pytest.mark.parametrize("arrives", ["before_the_check", "after_the_check"])
def test_whichever_wake_goes_on_is_told_what_was_done(tmp_path, reason, arrives):
    _die(tmp_path, "tool_done", reason)
    case = lives._open(tmp_path, lives.ANSWER)
    (first,) = case.store.wakes.pending()

    def another():
        case.store.wakes.raise_signal({"thread_id": first.thread_id, "reason": "test", "root_task_id": "task-bg"})

    if arrives == "before_the_check":
        another()
    _cleanup_runtime_repositories([case.agent])
    if arrives == "after_the_check":
        another()
    case.store.wakes.mark_handled(first.wake_signal_id)  # 原来那条还在退避，由后到的这条接着做。
    _later(case)
    assert len(case.model.seen) == 1 and "mail.txt" in case.model.seen[0] and not case.store.wakes.pending()
    assert (tmp_path / "owners/local/main/mail.txt").read_text(encoding="utf-8") == "第一封\n"


@pytest.mark.parametrize("waiting", ["the_goal", "the_goal_and_a_report_of_a_later_question", "nothing_until_later"])
def test_a_killed_step_of_a_goal_is_told_too(tmp_path, waiting):
    _die(tmp_path, "tool_done", GOAL)
    case = lives._open(tmp_path, lives.ANSWER, lives.ANSWER, lives.ANSWER)
    (goal_wake,) = case.store.wakes.pending()
    if waiting == "the_goal_and_a_report_of_a_later_question":
        case.store.messages.append({"thread_id": goal_wake.thread_id, "role": "user", "content": "再查一下", "channel": "feishu",
                                    "metadata": {"conversation_request_id": "request-2"}})
        case.store.wakes.raise_signal({"thread_id": goal_wake.thread_id, "reason": FINISHED, "root_task_id": "task-bg",
                                       "metadata": {"conversation_request_id": "request-2"}})
    if waiting == "nothing_until_later":
        case.store.wakes.mark_handled(goal_wake.wake_signal_id)
    _cleanup_runtime_repositories([case.agent])
    if waiting == "nothing_until_later":
        case.store.wakes.raise_signal({"thread_id": goal_wake.thread_id, "reason": "test", "root_task_id": "task-bg"})
    case.scheduler.tick(now=time.time() + 5)
    case.scheduler.tick(now=time.time() + 40)
    assert case.model.seen and "mail.txt" in case.model.seen[0]
    assert (tmp_path / "owners/local/main/mail.txt").read_text(encoding="utf-8") == "第一封\n"


def _write_named(root, name):
    return {"id": f"call-{name}", "name": "write_file",
            "input": {"path": str(Path(root) / f"owners/local/main/{name}.txt"), "content": f"{name}\n"}}


def _goal_life(root, name, run):
    case = lives._open(Path(root), *([_write_named(root, "first"), "第一步做完了"] if name == "second" else []),
                       _write_named(root, name), "die")
    if name == "second":
        thread = case.store.threads.get_or_create({"canonical_user_id": "user-1", "channel": "feishu",
                                                   "channel_conversation_id": "chat-1", "channel_user_id": "open-1"})
        case.store.tasks.bind({"task_id": "task-bg", "thread_id": thread.thread_id, "goal": "寄信", "status": "active"})
        if run != "task-bg":  # 目标还没走第一步，本人先问了一句：任务的运行记在那次提问的编号下。
            repo = case.agent.subagents.runtime_db
            asked = repo.record_run_creation(owner_id="local/main", goal="寄信", conversation_task_id="task-bg", role="main",
                                             thread_id=thread.thread_id, run_id=run, invocation_source="gateway")
            repo.settle_agent_attempt(agent_run_id=asked["agent_run_id"], attempt_id=asked["attempt_id"],
                                      payload={"runtime_status": "ok"})
        raise_goal_continuation_wake(case.store, case.store.goals.create(
            {"thread_id": thread.thread_id, "task_id": "task-bg", "objective": "寄信"}))
    _cleanup_runtime_repositories([case.agent])
    _later(case)


@pytest.mark.parametrize("first, run", [("finished", "task-bg"), ("compacted", "task-bg"), ("finished", "request-1")])
def test_a_goal_is_told_what_its_killed_step_did_and_not_the_finished_ones_again(tmp_path, first, run):
    code = "import sys; from agent_py_agent.tests.test_killed_background_turn import _goal_life; _goal_life(*sys.argv[1:])"
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    for name in ("second", "third"):  # 第一步做完，第二步和接着做的第三步都跑到一半没了。
        ended = subprocess.run([sys.executable, *flags, "-B", "-c", code, str(tmp_path), name, run],
                               capture_output=True, text=True, timeout=110)
        assert ended.returncode == 9, ended.stdout + ended.stderr
    case = lives._open(tmp_path, lives.ANSWER, lives.ANSWER)
    repo = case.agent.subagents.runtime_db
    if first == "compacted":  # 第一次执行不是做完了，而是上下文满了，同一步换了一次执行接着做。
        with repo.transaction() as conn:
            assert conn.execute(
                "UPDATE runtime_events SET payload_json=json_set(payload_json,'$.runtime_status','context_overflow') "
                "WHERE event_type IN ('agent_attempt.completed','agent_run.completed') AND attempt_id="
                "(SELECT attempt_id FROM agent_attempts ORDER BY attempt_generation LIMIT 1)").rowcount == 1
    _cleanup_runtime_repositories([case.agent])
    told = [Path(row["parameters"]["path"]).name for row in killed_step_carry(repo.told_by_killed_step("task-bg")).records]
    assert told == (["first.txt"] if first == "compacted" else []) + ["second.txt", "third.txt"]
    for later in (130, 300, 600):
        case.scheduler.tick(now=time.time() + later)
    assert all(f"{name}.txt" in case.model.seen[0] for name in ("first", "second", "third"))


def test_a_step_whose_records_cannot_be_read_waits_and_is_checked_again(tmp_path, monkeypatch, caplog):
    _die(tmp_path, "tool_done", FINISHED)
    case = lives._open(tmp_path, lives.ANSWER)
    with monkeypatch.context() as broken:
        broken.setattr(killed_turns, "_hand_back", lambda *_args: (_ for _ in ()).throw(OSError("synthetic")))
        _cleanup_runtime_repositories([case.agent])
    assert "status=unreadable" in caplog.text and case.agent.subagents.runtime_db.main_agent_recovery_block_for_task("task-bg")
    _check_what_the_last_process_left(case.agent)
    _later(case)
    assert len(case.model.seen) == 1 and "mail.txt" in case.model.seen[0]


@pytest.mark.parametrize("first", ["planning", "maintenance"])
def test_a_machine_that_was_off_for_days_still_tells_the_next_step(tmp_path, first):
    _die(tmp_path, "tool_done", FINISHED)
    case = lives._open(tmp_path, lives.ANSWER)
    repo = case.agent.subagents.runtime_db
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_attempts SET started_at=started_at-300000")
        conn.execute("UPDATE agent_runs SET created_at=created_at-300000, updated_at=updated_at-300000")
    if first == "planning":
        _check_what_the_last_process_left(case.agent)
    _cleanup_runtime_repositories([case.agent])
    _later(case)
    assert len(case.model.seen) == 1 and "mail.txt" in case.model.seen[0]
    assert (tmp_path / "owners/local/main/mail.txt").read_text(encoding="utf-8") == "第一封\n"


def test_records_that_are_gone_when_the_next_step_starts_are_named(tmp_path):
    from agent_py_agent.agent.conversation.runtime import _background_active_turn_tool_calls

    _die(tmp_path, "tool_done", FINISHED)
    case = lives._open(tmp_path, lives.ANSWER)
    _cleanup_runtime_repositories([case.agent])
    told = case.agent.subagents.runtime_db.told_by_killed_step("task-bg")
    request = SimpleNamespace(reason="thread_goal_continue", task_id="task-bg", wake_signal={})
    context = SimpleNamespace(task_objective="", task_path="")
    assert len(told["operations"]) == 1
    whole = _background_active_turn_tool_calls(request, context, None, told)
    assert [row["operation_id"] for row in whole.records] == told["operations"] and not whole.unreadable_sources
    later = _background_active_turn_tool_calls(request, context, None, {**told, "operations": [*told["operations"], "gone"]})
    assert later.unreadable_sources == ({"source": "killed_step", "error_type": "records_missing"},)


def test_a_stopped_step_is_not_taken_up_again(tmp_path):
    _die(tmp_path, "thinking", "test")
    case = lives._open(tmp_path, lives.ANSWER)
    repo = case.agent.subagents.runtime_db
    attempt = repo.main_agent_run_for_task("task-bg")["current_attempt_id"]
    with repo.transaction() as conn:
        conn.execute("INSERT INTO thread_stop_fences(attempt_id, thread_id, stop_id) VALUES(?, 'thread', 'stop')", (attempt,))
    _cleanup_runtime_repositories([case.agent])
    _later(case)
    assert case.model.seen == []


def test_a_monitor_round_is_left_to_its_own_recovery(tmp_path):
    lives._die(tmp_path, "thinking")
    case = lives._open(tmp_path, lives.ANSWER)
    _cleanup_runtime_repositories([case.agent])
    lives._run(case, 1_100, 1_140)
    assert lives._sent(case) == [lives.ANSWER] and lives._rounds(case)[1_000]["status"] == "done"
