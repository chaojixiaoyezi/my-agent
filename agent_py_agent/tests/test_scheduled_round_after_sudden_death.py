"""一次性提醒或监控跑到一半网关没了（kill -9、断电）：重启后按账上的事实自己接着走，不问人，也不重复做。"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common.tool_output_paths import tool_output_root
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    background_delivery,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_background_main_agent_runtime import (
    _native_probe,
    _provider_message_text,
)
from agent_py_agent.tests.test_scheduler_runtime import _create_job, _RetryDelivery

ANSWER = "该开会了。"


class _Model:
    name = "sudden-death"
    probe_tool_capability = _native_probe

    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    def generate(self, prompt, on_chunk=None, **kwargs):
        self.seen.append(prompt + _provider_message_text(kwargs))
        step = self.steps.pop(0)
        if step == "die":
            os._exit(9)
        return (ModelResponse(text="", backend=self.name, tool_use_blocks=[step]) if isinstance(step, dict)
                else ModelResponse(text=step, backend=self.name))


def _write(root, call_id="call-mail"):
    return {"id": call_id, "name": "write_file",
            "input": {"path": str(Path(root) / "owners/local/main/mail.txt"), "content": "第一封\n"}}


def _open(root, *steps):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(root), memory_path="memory.jsonl",
                                    orphan_supervision_interval_seconds=0), root)
    agent.backend = _Model(*steps)
    store, channels = agent.conversation_store, _RetryDelivery()
    channels.status = "sent"
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({
        "runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    return SimpleNamespace(agent=agent, model=agent.backend, store=store, channels=channels, scheduler=scheduler,
                           repo=agent.scheduler_repository)


def _first_life(root, moment):
    steps = {"thinking": ("die",), "tool_done": (_write(root), "die"), "tool_running": (_write(root),),
             "answered": (ANSWER,), "sending": (ANSWER,)}
    case = _open(Path(root), *steps[moment])
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1",
        "channel_user_id": "open-1", "now": 900.0})
    _create_job(case.agent, thread.thread_id, "开会提醒")
    if moment == "tool_running":
        case.agent.tools.tools["write_file"].execute = lambda *_args, **_kwargs: os._exit(9)
    if moment == "answered":
        background_delivery.project_user_reply = lambda *_args, **_kwargs: os._exit(9)
    if moment == "sending":
        def deliver(context, envelope):
            (Path(root) / "first-send.json").write_text(json.dumps([context.idempotency_key, envelope.content]))
            os._exit(9)
        case.channels.deliver = deliver
    case.agent.scheduler_service.enqueue_ready_runs(now=1_000)
    case.scheduler.tick(now=1_000)


def _die(root, moment):
    code = ("import sys; from agent_py_agent.tests.test_scheduled_round_after_sudden_death import _first_life; "
            "_first_life(*sys.argv[1:])")
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    ended = subprocess.run([sys.executable, *flags, "-B", "-c", code, str(root), moment],
                           capture_output=True, text=True, timeout=55)
    assert ended.returncode == 9, ended.stdout + ended.stderr


def _run(case, *times):
    for now in times:
        case.agent.scheduler_service.enqueue_ready_runs(now=now)
        case.scheduler.tick(now=now)


def _rounds(case):
    rows, errors = case.repo.history()
    assert not errors
    return {row["scheduled_for"]: row for row in rows}


def _sent(case):
    return [envelope.content for _context, envelope, _receipt in case.channels.attempts]


def _notices(case):
    job, = case.repo.list_jobs()[0]
    return [row["text"] for row in (case.repo.get_job(job["job_id"]).get("attention") or {}).get("notices", ())]


@pytest.mark.parametrize("moment", ("thinking", "answered"))
def test_a_round_that_sent_nothing_runs_again_by_itself(tmp_path, moment):
    _die(tmp_path, moment)
    case = _open(tmp_path, ANSWER, "下一轮照常。")
    _run(case, 1_100, 1_140)
    assert _sent(case) == [ANSWER]
    assert _rounds(case)[1_000]["status"] == "done" and not _notices(case)
    _run(case, 1_600)
    assert _sent(case) == [ANSWER, "下一轮照常。"], "下一轮按点运行"


@pytest.mark.parametrize("repeats", (False, True), ids=("model_reads_it", "model_repeats_it"))
def test_a_finished_tool_is_shown_to_the_next_run_and_never_done_twice(tmp_path, repeats):
    _die(tmp_path, "tool_done")
    mail = tmp_path / "owners/local/main/mail.txt"
    assert mail.read_text() == "第一封\n"
    mail.write_text("收件人已经处理\n")
    case = _open(tmp_path, *([_write(tmp_path, "call-again")] if repeats else []), ANSWER)
    _run(case, 1_100, 1_140)
    assert "write_file" in case.model.seen[0] and "第一封" in case.model.seen[0], "上一次做过的事要带给模型"
    assert mail.read_text() == "收件人已经处理\n", "已有回执的操作不能再执行一遍"
    assert _sent(case) == [ANSWER] and _rounds(case)[1_000]["status"] == "done" and not _notices(case)


def test_an_answer_cut_off_while_being_sent_goes_out_again_unchanged(tmp_path):
    _die(tmp_path, "sending")
    case = _open(tmp_path)
    _run(case, 1_100, 1_140)
    (context, envelope, _receipt), = case.channels.attempts
    assert [context.idempotency_key, envelope.content] == json.loads((tmp_path / "first-send.json").read_text())
    assert case.model.seen == [], "答复已经写好，不再叫一次模型"
    assert _rounds(case)[1_000]["status"] == "done" and not _notices(case)


@pytest.mark.parametrize("lost_record", (False, True), ids=("no_receipt", "record_lost"))
def test_what_cannot_be_continued_ends_with_one_sentence_and_the_next_round_runs(tmp_path, lost_record):
    _die(tmp_path, "tool_done" if lost_record else "tool_running")
    if lost_record:
        for index in tmp_path.rglob("index.jsonl"):
            if index.parent == tool_output_root(index.parents[2]):
                index.unlink()
    case = _open(tmp_path, "下一轮照常。")
    _run(case, 1_100, 1_140)
    ended = _rounds(case)[1_000]
    assert (ended["status"], ended["error_code"]) == (("done", "") if lost_record else ("unknown", "SCHEDULER_RUNNER_DIED"))
    notice, = _notices(case)
    assert "write_file" in notice if lost_record else "结果未确认" in notice
    assert "已发生" not in notice and "未发生" not in notice, "不能让人先选一个才往下走"
    assert _sent(case) == [] and case.model.seen == []
    _run(case, 1_600)
    assert "下一轮照常。" in _sent(case)


def test_a_busy_ledger_decides_nothing(tmp_path):
    _die(tmp_path, "thinking")
    ledger, = tmp_path.rglob(runtime_db_path(Path("x")).name)
    holder = sqlite3.connect(ledger)
    holder.execute("BEGIN IMMEDIATE")
    case = _open(tmp_path, ANSWER)
    assert not _rounds(case)
    holder.rollback()
    _run(case, 1_100, 1_140)
    assert _sent(case) == [ANSWER] and _rounds(case)[1_000]["status"] == "done"


def test_a_round_parked_by_an_ordinary_restart_is_not_taken_for_cancelled(tmp_path):
    """普通重启收回执行权时，执行轮记为 cancelled；这一轮还在调度账里，任务不能跟着被取消。"""
    _die(tmp_path, "tool_done")
    home = tmp_path / "owners/local/main"
    with sqlite3.connect(runtime_db_path(home)) as ledger:
        ledger.execute("UPDATE agent_attempts SET status='cancelled', ended_at=1")
        ledger.execute("UPDATE agent_runs SET status='cancelled'")
        ledger.execute("DELETE FROM resource_locks")
    link, = (path for path in home.rglob("conversations/tasks/srun_*.json"))
    assert owner_wake_discovery._filter_by_runtime_authority(home, [link.stem], {link.stem: link}) == []
    assert json.loads(link.read_text(encoding="utf-8"))["status"] == "active"
