"""后台一步跑到一半网关被强杀：重启后账上说得清的自己接着做完，说不清的留着等本人，不重复做。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.cli.gateway_loops import _cleanup_runtime_repositories
from agent_py_agent.cli.gateway_process import _recover_gateway_stale_attempts
from agent_py_agent.tests import test_scheduled_round_after_sudden_death as lives

FINISHED = "subagent_runner_finished"


def _first_life(root, moment, reason):
    case = lives._open(Path(root), *(("die",) if moment == "thinking" else (lives._write(root), "die")))
    if moment == "tool_running":
        case.agent.tools.tools["write_file"].execute = lambda *_args, **_kwargs: os._exit(9)
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "open-1"})
    case.store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "寄信", "channel": "feishu",
                                "metadata": {"conversation_request_id": "task-bg"}})
    case.store.tasks.bind({"task_id": "task-bg", "thread_id": thread.thread_id, "goal": "寄信", "status": "active"})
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


@pytest.mark.parametrize("moment, reason", [("tool_running", FINISHED), ("tool_done", "test")],
                         ids=["tool_was_running", "next_step_would_not_know"])
def test_a_step_that_might_be_done_twice_waits_for_the_person(tmp_path, moment, reason):
    _die(tmp_path, moment, reason)
    case = lives._open(tmp_path, lives.ANSWER)
    _cleanup_runtime_repositories([case.agent])
    _later(case)
    assert case.model.seen == [] and case.store.wakes.pending()
    assert case.agent.subagents.runtime_db.main_agent_recovery_block_for_task("task-bg")["reason"] == "unknown_run_status"


def test_another_wake_of_the_task_that_would_not_know_what_was_done_keeps_it_waiting(tmp_path):
    _die(tmp_path, "tool_done", FINISHED)
    case = lives._open(tmp_path, lives.ANSWER)
    (first,) = case.store.wakes.pending()
    case.store.wakes.raise_signal({"thread_id": first.thread_id, "reason": "thread_goal_continue", "root_task_id": "task-bg"})
    _cleanup_runtime_repositories([case.agent])
    _later(case)
    assert case.model.seen == [] and len(case.store.wakes.pending()) == 2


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
