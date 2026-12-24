"""一次性提醒或监控跑到一半网关没了（kill -9、断电）：重启后按账上的事实自己接着走，不问人，也不重复做。"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common.tool_output_paths import tool_output_root
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    background_delivery,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler import recovery
from agent_py_agent.agent.scheduler.control import recover_monitor
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests.test_background_main_agent_runtime import (
    _native_probe,
    _provider_message_text,
)
from agent_py_agent.tests.test_scheduler_runtime import _create_job, _RetryDelivery

ANSWER = "该开会了。"
SHIPPED = "已发货 3 单"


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


def _ship_orders(root, _params, **_kwargs):
    """有外部效果的固定脚本；沙箱在测试机上不可用，只替换执行，账本、领取和回执都是真的。"""
    with (Path(root) / "shipped.log").open("a") as log:
        log.write("shipped\n")
    body = {"ok": True, "exit_code": 0, "stdout": SHIPPED}
    return ToolHandlerOutcome("scripts", True, json.dumps(body, ensure_ascii=False), result_envelope=body)


def _script_monitor(case, thread_id, kind):
    ScriptStore(case.agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor(id="ship", kind="script", name="发货", metadata={"effects": "external"}), "print('x')")
    script = {"pre_script": "ship"} if kind == "pre_script" else {"execution_target": resolve_execution_target(
        case.agent, {"kind": "script", "asset_id": "ship", "input_ref": {"inputs": {}}})[0]}
    case.repo.create_job(SchedulerJobCreateRequest(
        name="发货", prompt="有异常就告诉我", thread_id=thread_id, source_task_id="", source_request_id="ship", now=900,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1_000, "timezone": "UTC"},
        misfire_grace_seconds=60, delivery={"mode": "origin"}, creator={"local": True}, **script))


def _open(root, *steps):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(root), memory_path="memory.jsonl",
                                    orphan_supervision_interval_seconds=0), root)
    agent.backend = _Model(*steps)
    store, channels = agent.conversation_store, _RetryDelivery()
    channels.status = "sent"
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.tools.tools["scripts"].execute = partial(_ship_orders, root)
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({
        "runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    return SimpleNamespace(agent=agent, model=agent.backend, store=store, channels=channels, scheduler=scheduler,
                           repo=agent.scheduler_repository)


def _first_life(root, moment):
    from agent_py_agent.agent.user_space import kept_files

    kept_files.declare_writable_process()
    steps = {"thinking": ("die",), "tool_done": (_write(root), "die"), "tool_running": (_write(root),),
             "answered": (ANSWER,), "tool_answered": (_write(root), ANSWER), "sending": (ANSWER,), "quiet_stored": (ANSWER,),
             "pre_script": (), "execution_target": (), "pre_script_running": ()}
    case = _open(Path(root), *steps[moment])
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1",
        "channel_user_id": "open-1", "now": 900.0})
    case.store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "定时提醒我", "channel": "feishu"})
    if moment in ("pre_script", "execution_target", "pre_script_running"):
        _script_monitor(case, thread.thread_id, moment.removesuffix("_running"))
    else:
        _create_job(case.agent, thread.thread_id, "开会提醒")
    if moment == "tool_running":
        case.agent.tools.tools["write_file"].execute = lambda *_args, **_kwargs: os._exit(9)
    if moment in ("answered", "tool_answered"):
        background_delivery.project_user_reply = lambda *_args, **_kwargs: os._exit(9)
    if moment == "quiet_stored":
        _make_quiet(case)
        stored = background_delivery._commit_background_response
        background_delivery._commit_background_response = lambda *args, **kwargs: (stored(*args, **kwargs), os._exit(9))
    if moment == "pre_script":
        note = case.repo.record_pre_script
        case.repo.record_pre_script = lambda run, claim, seen: (
            note(run, claim, seen) if seen["status"] == "started" else os._exit(9))
    if moment == "pre_script_running":
        case.agent.tools.tools["scripts"].execute = lambda *_args, **_kwargs: os._exit(9)
    if moment == "execution_target":
        case.repo.record_rule_result = lambda *_args, **_kwargs: os._exit(9)
    if moment == "sending":
        def deliver(context, envelope):
            (Path(root) / "first-send.json").write_text(json.dumps([context.idempotency_key, envelope.content]))
            os._exit(9)
        case.channels.deliver = deliver
    case.agent.scheduler_service.enqueue_ready_runs(now=1_000)
    case.scheduler.tick(now=1_000)


def _make_quiet(case):
    job, = case.repo.list_jobs()[0]
    case.repo.update_job(job["job_id"], patch={"delivery": {"mode": "local"}}, expected_version=job["version"], now=950)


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


@pytest.mark.parametrize("moment", ("tool_done", "tool_answered"))
@pytest.mark.parametrize("repeats", (False, True), ids=("model_reads_it", "model_repeats_it"))
def test_a_finished_tool_is_shown_to_the_next_run_and_never_done_twice(tmp_path, repeats, moment):
    _die(tmp_path, moment)
    mail = tmp_path / "owners/local/main/mail.txt"
    assert mail.read_text() == "第一封\n"
    mail.write_text("收件人已经处理\n")
    case = _open(tmp_path, *([_write(tmp_path, "call-again")] if repeats else []), ANSWER)
    _run(case, 1_100, 1_140)
    assert "write_file" in case.model.seen[0] and "第一封" in case.model.seen[0], "上一次做过的事要带给模型"
    assert mail.read_text() == "收件人已经处理\n", "已有回执的操作不能再执行一遍"
    assert _sent(case) == [ANSWER] and _rounds(case)[1_000]["status"] == "done" and not _notices(case)


@pytest.mark.parametrize("kind", ("pre_script", "execution_target"))
def test_a_script_that_has_ended_is_not_run_a_second_time(tmp_path, kind):
    """脚本跑完、回执已经落账，还没记进这一轮就没了：不再跑一遍，它的输出接着用。"""
    _die(tmp_path, kind)
    case = _open(tmp_path, ANSWER)
    _run(case, 1_100, 1_140)
    assert (tmp_path / "shipped.log").read_text() == "shipped\n"
    if kind == "pre_script":
        assert SHIPPED in case.model.seen[0] and _sent(case) == [ANSWER]
    else:
        answer, = _sent(case)
        assert SHIPPED in answer and case.model.seen == []
    assert _rounds(case)[1_000]["status"] == "done" and not _notices(case)


def test_recovering_a_monitor_by_hand_does_not_lock_itself(tmp_path, monkeypatch):
    """手动恢复先于后台恢复碰到这一轮：在账本写锁内裁决，不能再去取脚本库的同一把锁。"""
    _die(tmp_path, "pre_script_running")
    with monkeypatch.context() as patch:
        patch.setattr(recovery, "recover_run_page", lambda *_args, **_kwargs: [])  # 启动时账本正忙，后台恢复推迟
        case = _open(tmp_path)
    job, = case.repo.list_jobs()[0]
    done = []
    Thread(target=lambda: done.append(recover_monitor(
        case.agent, case.repo, job["job_id"], job["version"], host_foreground_interactive=True)), daemon=True).start()
    deadline = time.monotonic() + 30
    while not done and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done, "恢复一直没有返回"
    assert _rounds(case)[1_000]["status"] == "unknown" and not (tmp_path / "shipped.log").exists()


@pytest.mark.parametrize("died", (True, False), ids=("sudden_death", "close_refused"))
def test_a_quiet_round_is_closed_with_the_answer_it_has_stored(tmp_path, died):
    """不通知人的监控：答复已留在会话里，这一轮没来得及收口。补收口，不再问模型，也不变成对外发送。"""
    if died:
        _die(tmp_path, "quiet_stored")
        case = _open(tmp_path)
    else:
        case = _open(tmp_path, ANSWER)
        thread = case.store.threads.get_or_create({"canonical_user_id": "user-1", "channel": "feishu",
            "channel_conversation_id": "chat-1", "channel_user_id": "open-1", "now": 900.0})
        _create_job(case.agent, thread.thread_id, "开会提醒")
        _make_quiet(case)
        close, case.repo.finish_run = case.repo.finish_run, Mock(side_effect=BlockingIOError(11, "synthetic busy"))
        with suppress(BlockingIOError):
            _run(case, 1_000)
        case.repo.finish_run = close
    asked = len(case.model.seen)
    _run(case, 1_100, 1_140)
    job, = case.repo.list_jobs()[0]
    kept = [row.content for row in case.store.messages.recent(job["thread_id"], limit=20) if row.role == "assistant" and row.content]
    assert kept == [ANSWER] and _sent(case) == [] and len(case.model.seen) == asked
    ended = _rounds(case)[1_000]
    assert (ended["status"], ended["delivery_status"]) == ("done", "local_only") and not _notices(case)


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
