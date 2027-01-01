"""定时取消在缺权威旧子代理上的收敛、日志止刷与 runtime-stale-attempts 管理员结清（TUI 与飞书 owner 同测）。"""
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.runtime_reconciliation import inspect_parent_terminal
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.control import cancel_scheduled_task
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRunFinish
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.subagents.cancellation_hosts import FrozenRunnerStop
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.cli import home_runtime_commands as cli_commands
from agent_py_agent.tests.test_fw41_w2_capability_and_idle_approvals import _make_blocked_run
from agent_py_agent.tests.test_schedule_control import _agent, _job
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case

DAY = 86400.0
OWNERS = ("tui-local-main", "feishu-group")


@pytest.fixture(autouse=True)
def _fresh_stop_log_state(monkeypatch):
    monkeypatch.setattr(cancellation, "_stop_failure_signatures", OrderedDict())
    monkeypatch.setattr(cancellation, "_stop_failure_escalations", OrderedDict(), raising=False)


# 函数用途: 建一个 TUI(local/main) 或飞书群 owner 的真实 Agent 与一条已有 TaskLink 的 waiting 定时运行。
def _waiting_scheduler_run(tmp_path, owner):
    if owner == "tui-local-main":
        agent, _source, _private, job, _actor, _scope = local_case(tmp_path)
    else:
        agent = _agent(tmp_path, group="oc_group")
        job = _job(agent, "ou_a", "飞书群监控")
    repo = agent.scheduler_repository
    run = repo.reserve_manual_run(job["job_id"])
    agent.scheduler_service.enqueue_ready_runs(now=run["dispatch_after"])
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    claim = agent.scheduler_service.claim_wake(signal, now=run["dispatch_after"]).claim
    assert claim is not None
    repo.mark_run_running(run["run_id"], claim.claim_id)
    agent.scheduler_service.park_waiting(claim)
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"
    return agent, repo, repo.get_active_run(run["run_id"])


def _child(agent, run, goal="旧子代理"):
    attrs = {"conversation_task_id": run["run_id"], "conversation_thread_id": run["thread_id"]}
    agent._current_run_params = RunParams(task_id=run["run_id"], request_id=run["run_id"], task_attributes=attrs)
    return agent.subagents.create_run(goal=goal, thought="测试", plan=["读资料"], parent_id=run["run_id"],
                                      root_id=run["run_id"], attributes=dict(attrs))


def _dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


# LLM: 复刻 srun_d6dffa3c 子代理：已 CANCELLED、AgentRun 权威行缺失（旧库），宿主记录按 shape 不同。
#   hard_died: 进程外 runner 硬死，会话停在 running、无 session 身份对齐 —— 工具退出永远无法自证。
#   self_closed: 会话自行收尾 completed，但旧记录 attempt 与取消回执不对齐 —— 身份不可用，宿主已退出。
#   shared_host: 两个子代理共用同一宿主 launch/pid（身份齐全、均已自行收尾）—— 原先报 RUNNER_EXIT_UNCONFIRMED。
# 函数用途: 把一个子代理改写成缺权威的旧终态记录。
def _legacy_cancelled(agent, child, *, pid, birth="", session_status="running", heartbeat_at=None,
                      launch_id="legacy-launch", session_attempt="legacy-session-attempt", fresh_session_id=True):
    old = time.time() - 30 * DAY
    attempt = f"legacy-attempt-{child.id[-6:]}"

    def publish(task):
        task.status, task.failure_type, task.ended_at = "CANCELLED", "cancelled", old
        task.runner_active_attempt_id = ""
        task.attributes["background_start"] = {"launch_id": launch_id, "attempt_id": attempt, "status": "running",
                                               "updated_at": old, "pid": pid,
                                               **({"pid_birth_token": birth} if birth else {})}
        task.attributes["cancel_subagents"] = {
            "cancel_status": "CANCELLED", "source": "conversation_control", "reason": "conversation_user_stop",
            "cancelled_at": old, "abandoned_attempt_id": attempt,
            "stop_receipt": {"schema": "runner-stop.v1", "run_id": task.id, "attempt_id": attempt, "pid": pid,
                             "birth_token": birth, "launch_id": launch_id, "runner_status": "cooperative_requested"},
        }
        closed = session_status in {"completed", "failed"}
        task.attributes["runner_session"] = {
            "schema_version": "runner_session_pool.v1", "run_id": task.id, "attempt_id": session_attempt,
            "session_id": f"runsess-{task.id}-legacy" if fresh_session_id else "", "launch_id": launch_id,
            "worker_pid": pid, "worker_birth_token": birth, "in_process": False, "interval_seconds": 5.0,
            "status": session_status, "started_at": old - 60,
            "heartbeat_at": old if heartbeat_at is None else heartbeat_at, "ended_at": old if closed else 0.0,
        }

    agent.subagents.mutate(child.id, publish)
    repo = agent.subagents.runtime_db
    with closing(sqlite3.connect(repo.db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        row = repo.agent_run_for_run_id(child.id)
        assert row is not None
        conn.execute("DELETE FROM agent_runs WHERE agent_run_id = ?", (row["agent_run_id"],))
    assert repo.agent_run_for_run_id(child.id) is None
    return attempt


def _delete_job_and_cancel(agent, repo, run):
    job = repo.get_job(run["job_id"])
    repo.delete_job(job["job_id"], expected_version=job["version"])
    facts = cancel_scheduled_task(agent, repo, repo.get_active_run(run["run_id"]))
    return facts


def _backdate_run(repo, run_id, days=30):
    old = time.time() - days * DAY
    with repo._mutation_scope() as (state, admission):
        row = state["runs"][run_id]
        state["runs"][run_id] = {**row, "cancel_requested_at": old, "updated_at": old, "waiting_since": old}
        repo._write_store_unlocked(state, admission)
    return repo.get_active_run(run_id)


def _child_failures(facts):
    return sorted(row.get("error_code") or row.get("reason_code") or "" for row in
                  ((facts.get("resources") or {}).get("children") or {}).get("failed", ()))


def _cli(monkeypatch, capsys, agent, *, settle, days=1.0):
    monkeypatch.setattr(cli_commands, "make_agent", lambda _args: agent)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("unexpected interactive prompt"))
    assert cli_commands.cmd_runtime_stale_attempts(SimpleNamespace(settle=settle, older_than_days=days, json=True)) == 0
    return json.loads(capsys.readouterr().out)


def _late_self_close(agent, child):
    def close(task):
        session = dict(task.attributes["runner_session"])
        session.update(status="completed", ended_at=float(session["started_at"]) + 30)
        task.attributes["runner_session"] = session

    agent.subagents.mutate(child.id, close)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("shape", ["legacy_session", "shared_host"])
def test_legacy_cancelled_child_with_proven_dead_hosts_converges_automatically(tmp_path, owner, shape):
    agent, repo, run = _waiting_scheduler_run(tmp_path, owner)
    dead = _dead_pid()
    first = _child(agent, run)
    if shape == "shared_host":
        # 两个旧子代理共用同一宿主身份；它们都缺权威，原实现只给 shared_host_cooperative，永远 RUNNER_EXIT_UNCONFIRMED。
        second = _child(agent, run, goal="同宿主旧子代理")
        for child in (first, second):
            attempt = f"legacy-attempt-{child.id[-6:]}"
            _legacy_cancelled(agent, child, pid=dead, birth="legacy-birth", launch_id="shared-launch",
                              session_attempt=attempt)
        selected, first_codes = (first, second), ["RUNNER_EXIT_UNCONFIRMED", "RUNNER_EXIT_UNCONFIRMED"]
    else:
        # 旧会话没有 session 身份：停止义务永远开放，身份不可用。
        _legacy_cancelled(agent, first, pid=dead, fresh_session_id=False)
        selected, first_codes = (first,), ["RUNNER_WORKER_EXIT_UNCONFIRMED"]

    # 首次停止时会话仍停在 running：宿主已死但工具退出未自证，按三态保持未确认并留下缺权威未结标记。
    facts = _delete_job_and_cancel(agent, repo, run)
    assert facts["status"] == "cancel_requested" and _child_failures(facts) == first_codes, facts
    assert all("orphan_stop_pending" in agent.subagents.load(child.id).attributes for child in selected)
    assert repo.get_active_run(run["run_id"])["cancel_cleanup_confirmed"] is False

    # 原 runner 迟到的收尾回执落盘后，下一次调度重试凭“记录宿主全部确证退出+会话自行收尾”收敛。
    for child in selected:
        _late_self_close(agent, child)
    facts = cancel_scheduled_task(agent, repo, repo.get_active_run(run["run_id"]))

    assert _child_failures(facts) == [], facts
    cancelled = {row["run_id"]: row for row in facts["resources"]["children"]["cancelled"]}
    for child in selected:
        report = cancelled[child.id]["pid_report"]
        assert report["status"] == "exited" and report["exit_proof"] == "legacy_recorded_hosts_exited"
        assert report["recorded_pids"] == [dead]
        assert "orphan_stop_pending" not in agent.subagents.load(child.id).attributes
    assert facts["status"] == "stopped", facts
    assert repo.get_active_run(run["run_id"]) is None
    assert repo.pending_cancellation_runs() == []


@pytest.mark.parametrize("owner", OWNERS)
def test_srun_d6dffa3c_hard_died_legacy_child_stays_unconfirmed_then_admin_settle_converges(
        tmp_path, owner, monkeypatch, capsys, caplog):
    agent, repo, run = _waiting_scheduler_run(tmp_path, owner)
    child = _child(agent, run)
    _legacy_cancelled(agent, child, pid=_dead_pid(), session_status="running", fresh_session_id=False)

    facts = _delete_job_and_cancel(agent, repo, run)
    # 三态：宿主虽已退出，硬死 runner 的前台工具无法自证退出，自动路径不得宣称已确认。
    assert facts["status"] == "cancel_requested" and _child_failures(facts) == ["RUNNER_WORKER_EXIT_UNCONFIRMED"]
    stuck = repo.get_active_run(run["run_id"])
    assert stuck["status"] == "waiting" and stuck["cancel_requested_at"] and stuck["cancel_cleanup_confirmed"] is False
    assert agent.conversation_store.tasks.load(run["run_id"]).status == "cancelled"
    assert agent.subagents.load(child.id).status == "CANCELLED"
    stuck = _backdate_run(repo, run["run_id"])

    # 调度每拍重试：退避到上限后只告警一次，后续同签名降为 DEBUG。本用例只验告警止刷与管理员显式结清，
    #   关掉调度自行结清出口（它由 test_scheduler_stuck_round_self_heal 覆盖）。
    agent.scheduler_service.cancel_settlement_handler = None
    clock = [1000.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    agent.scheduler_service.cancel_retry_config_provider = lambda: SimpleNamespace(
        orphan_supervision_interval_seconds=1, scheduler_cancel_retry_max_seconds=2)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=cancellation.__name__):
        for step in range(8):
            clock[0] = 1000.0 + 3 * step
            agent.scheduler_service.prepare_tick_slice(now=time.time(), deadline=clock[0] + 30, limit=16,
                                                       notify=lambda: None)
    records = [row for row in caplog.records if "SUBAGENT_STOP_UNCONFIRMED" in row.getMessage()
               and child.id in row.getMessage()]
    warnings = [row for row in records if row.levelno == logging.WARNING]
    assert len(records) >= 6, [row.getMessage() for row in records]
    assert len(warnings) == 2, [row.getMessage() for row in warnings]
    assert "escalation" not in warnings[0].getMessage()
    # 退避到上限的告警说明由调度自行结清、管理员可在对话里提前结清，不再让人去终端执行命令。
    assert ("escalation=self_settle_at_backoff_saturation next_action=scheduler_settles_round_as_uncertain"
            " admin_chat_action=runtime_governance(action=settle_stale_attempts)") in warnings[1].getMessage()
    assert "my-agent " not in warnings[1].getMessage()
    assert all(row.levelno == logging.DEBUG for row in records[2:])
    assert repo.get_active_run(run["run_id"])["cancel_cleanup_confirmed"] is False

    preview = _cli(monkeypatch, capsys, agent, settle=False)
    item = next(row for row in preview["scheduler_cancellations"] if row["run_id"] == run["run_id"])
    assert item["eligible"] is True and item["settled"] is False and item["reason_code"] == "CANCEL_CLEANUP_SETTLEABLE"
    assert item["settlement"]["runner_exit_counts"] == {"unknown": 1}
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"

    settled = _cli(monkeypatch, capsys, agent, settle=True)
    item = next(row for row in settled["scheduler_cancellations"] if row["run_id"] == run["run_id"])
    assert item["settled"] is True, item
    assert repo.get_active_run(run["run_id"]) is None
    assert repo.pending_cancellation_runs() == []
    assert repo.get_job(run["job_id"], include_deleted=True)["cancel_pending_run_ids"] == []
    history, errors = repo.history(job_id=run["job_id"])
    terminal = next(row for row in history if row["run_id"] == run["run_id"])
    assert not errors and terminal["status"] == "cancelled" and terminal["cancel_cleanup_confirmed"] is True
    receipt = terminal["cancel_cleanup_settlement"]
    assert receipt["schema"] == "scheduler-cancel-admin-settlement.v1" and receipt["admin_authorized"] is True
    assert receipt["unknown_runner_run_ids"] == [child.id]
    # 子代理业务状态与未结标记原样保留：管理员结清不改写子代理事实。
    assert agent.subagents.load(child.id).status == "CANCELLED"

    calls = []
    agent.scheduler_service.cancellation_handler = calls.append
    clock[0] += 100
    agent.scheduler_service.prepare_tick_slice(now=time.time(), deadline=clock[0] + 30, limit=16, notify=lambda: None)
    assert calls == []
    again = _cli(monkeypatch, capsys, agent, settle=True)
    assert all(row["run_id"] != run["run_id"] for row in again["scheduler_cancellations"])


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("case", ["recent", "alive_host", "fresh_heartbeat"])
def test_admin_settle_refuses_recent_or_live_runner(tmp_path, owner, case, monkeypatch, capsys):
    agent, repo, run = _waiting_scheduler_run(tmp_path, owner)
    child = _child(agent, run)
    if case == "alive_host":
        pid = os.getpid()
        birth = capture_process_birth_token(pid)
        assert birth
        _legacy_cancelled(agent, child, pid=pid, birth=birth, session_status="running", fresh_session_id=False)
    elif case == "fresh_heartbeat":
        _legacy_cancelled(agent, child, pid=_dead_pid(), session_status="running", heartbeat_at=time.time(),
                          fresh_session_id=False)
    else:
        _legacy_cancelled(agent, child, pid=_dead_pid(), session_status="running", fresh_session_id=False)
    facts = _delete_job_and_cancel(agent, repo, run)
    assert facts["status"] == "cancel_requested" and _child_failures(facts)
    if case != "recent":
        _backdate_run(repo, run["run_id"])

    result = _cli(monkeypatch, capsys, agent, settle=True)
    item = next(row for row in result["scheduler_cancellations"] if row["run_id"] == run["run_id"])
    expected = {"recent": "OLDER_THAN_FILTER", "alive_host": "CHILD_RUNNER_STILL_ALIVE",
                "fresh_heartbeat": "CHILD_RUNNER_HEARTBEAT_FRESH"}[case]
    assert item["reason_code"] == expected and item["settled"] is False and item["eligible"] is False, item
    current = repo.get_active_run(run["run_id"])
    assert current["status"] == "waiting" and current["cancel_cleanup_confirmed"] is False
    assert "cancel_cleanup_settlement" not in current


def test_attempt_signaled_or_unknown_host_never_auto_confirms_legacy_exit():
    dead = _dead_pid()
    basis = cancellation.LegacyRunnerExitBasis(((dead, ""),), True, True)

    def stop(run_id, signal, hosts=basis):
        report = {"run_id": run_id, "runtime_authority": {"status": "authority_absent"}, "thread_interrupt": signal}
        return cancellation.FrozenSubagentStop(report, FrozenRunnerStop({"status": "identity_unavailable"}),
                                               legacy_exit=hosts)

    live = cancellation.LegacyRunnerExitBasis(((os.getpid(), ""),), True, True)
    unclosed = cancellation.LegacyRunnerExitBasis(((dead, ""),), False, True)
    incomplete = cancellation.LegacyRunnerExitBasis(((dead, ""),), True, False)
    result = cancellation.cleanup_subagent_stops(cancellation.FrozenSubagentStops((
        stop("run-signaled", "attempt_signaled"), stop("run-pid-reused", "not_found", live),
        stop("run-tools-open", "not_found", unclosed), stop("run-session-host-missing", "not_found", incomplete),
        stop("run-proven", "not_found"),
    )))
    codes = {}
    for row in result["failed"]:
        codes.setdefault(row["run_id"], set()).add(row["error_code"])
    assert codes == {
        "run-signaled": {"RUNNER_WORKER_EXIT_UNCONFIRMED", "RUNNER_EXIT_UNCONFIRMED"},
        "run-pid-reused": {"RUNNER_WORKER_EXIT_UNCONFIRMED"},
        "run-tools-open": {"RUNNER_WORKER_EXIT_UNCONFIRMED"},
        "run-session-host-missing": {"RUNNER_WORKER_EXIT_UNCONFIRMED"},
    }
    proven = next(row for row in result["cancelled"] if row["run_id"] == "run-proven")
    assert proven["pid_report"]["status"] == "exited" and proven["pid_report"]["recorded_pids"] == [dead]
    assert cancellation.recorded_host_state(os.getpid(), "") == "unknown"
    assert cancellation.recorded_host_state(os.getpid(), capture_process_birth_token(os.getpid())) == "alive"
    assert cancellation.recorded_host_state(dead, "any-token") == "exited"


def test_saturated_logging_keeps_warning_for_live_runner_and_resets_on_signature_change(caplog):
    unconfirmed = {"run_id": "run-log", "error_code": "RUNNER_WORKER_EXIT_UNCONFIRMED"}
    alive = {"run_id": "run-log", "error_code": "RUNNER_WORKER_STILL_ALIVE"}

    def retry(row, attempts, saturated=True):
        with cancellation.subagent_stop_retry_logging(attempts=attempts, next_retry_s=900, backoff_saturated=saturated):
            cancellation.cleanup_subagent_stops(cancellation.FrozenSubagentStops(failed=(row,)))

    with caplog.at_level(logging.DEBUG, logger=cancellation.__name__):
        for attempt, row in enumerate((unconfirmed, unconfirmed, unconfirmed, alive, alive, unconfirmed), start=5):
            retry(row, attempt)
    levels = [(row.levelno, "escalation" in row.getMessage()) for row in caplog.records]
    assert levels == [
        (logging.WARNING, True), (logging.DEBUG, True), (logging.DEBUG, True),
        (logging.WARNING, False), (logging.WARNING, False), (logging.WARNING, True),
    ]


# 函数用途: 经原唤醒领取建出带 TaskLink 的定时运行并结束为 cancelled（任务链接仍为 active，模拟收尾前）。
def _finished_srun(agent, repo, template):
    job = repo.create_job(SchedulerJobCreateRequest(
        name="已结束监控", prompt="合成检查", thread_id=template["source_thread_id"], schedule=template["schedule"],
        creator=template.get("creator")))[0]
    run = repo.reserve_manual_run(job["job_id"])
    agent.scheduler_service.enqueue_ready_runs(now=run["dispatch_after"])
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    claim = agent.scheduler_service.claim_wake(signal, now=run["dispatch_after"]).claim
    repo.mark_run_running(run["run_id"], claim.claim_id)
    child, _ = _make_blocked_run(agent, parent_id=run["run_id"], root_id=run["run_id"], depth=1)
    repo.finish_run(run["run_id"], claim.claim_id, SchedulerRunFinish(status="cancelled"))
    return run["run_id"], child


def _gone_srun(agent, repo, template, count):
    # 先在真实活动根下登记，再模拟该临时账本的旧父行已经消失，不能在失效父级下新建。
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name=f"历史监控{count}", prompt="合成检查", thread_id=template["source_thread_id"],
        schedule=template["schedule"], creator=template.get("creator")))
    parent = repo.reserve_manual_run(job["job_id"])["run_id"]
    children = [_make_blocked_run(agent, parent_id=parent, root_id=parent, depth=1)[0] for _ in range(count)]
    with repo._mutation_scope() as (ledger, admission):
        assert ledger["runs"].pop(parent)["status"] == "queued"
        repo._write_store_unlocked(ledger, admission)
    assert repo.get_active_run(parent) is None
    return parent, children


# 函数用途: 把能力申请行的创建/更新时间回拨到 days 天前（旧申请投影）。
def _age_capability_row(agent, run_id, days):
    old = time.time() - days * DAY

    def backdate(task):
        task.created_at = old
        task.updated_at = old

    agent.subagents.mutate(run_id, backdate)
    current = agent.subagents.load(run_id)
    assert max(current.created_at, current.updated_at) <= old + 1


@pytest.mark.parametrize("owner", OWNERS)
def test_capability_rows_under_ended_or_gone_srun_parents_settle_and_live_parents_fail_closed(
        tmp_path, owner, monkeypatch, capsys):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders

    agent, repo, live_run = _waiting_scheduler_run(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    template = repo.get_job(live_run["job_id"])
    ended, ended_row = _finished_srun(agent, repo, template)
    # 原实现把 v2 历史索引的行摘要当 JSON 解析，任何已有历史的 srun 父级都报 PROOF_INCOMPLETE。
    assert inspect_parent_terminal(agent, ended)["reason_code"] == "DURABLE_TASK_ACTIVE"
    agent.conversation_store.tasks.update_status({"task_id": ended, "status": "cancelled"})
    proof = inspect_parent_terminal(agent, ended)
    assert proof["eligible"] is True and proof["proof_source"] == "scheduler.effect_run", proof

    _, (gone_old, gone_recent) = _gone_srun(agent, repo, template, 2)
    _age_capability_row(agent, gone_old.id, 30)
    processing, (processing_old,) = _gone_srun(agent, repo, template, 1)
    write_json_file_atomic(paths.processing / f"{processing}.json", {"id": processing, "status": "running"})
    _age_capability_row(agent, processing_old.id, 30)
    live_old, _ = _make_blocked_run(agent, parent_id=live_run["run_id"], root_id=live_run["run_id"], depth=1)
    _age_capability_row(agent, live_old.id, 30)
    gateway_processing = "gw-req-processing"
    write_json_file_atomic(paths.processing / f"{gateway_processing}.json", {"id": gateway_processing, "status": "running"})
    gateway_old, _ = _make_blocked_run(agent, parent_id=gateway_processing, root_id=gateway_processing, depth=1)
    _age_capability_row(agent, gateway_old.id, 30)

    out = _cli(monkeypatch, capsys, agent, settle=True)
    assert set(out["settled_capability_run_ids"]) == {ended_row.id, gone_old.id}, out["unproven_capability_requests"]
    unproven = {row["run_id"]: row["reason_code"] for row in out["unproven_capability_requests"]}
    for kept in (gone_recent, processing_old, live_old, gateway_old):
        assert unproven[kept.id] == "PARENT_TERMINAL_UNPROVEN"
        assert agent.subagents.load(kept.id).capability_requests[0].status == "OPEN"
    for closed in (ended_row, gone_old):
        assert agent.subagents.load(closed.id).capability_requests[0].status == "CLOSED"
    assert repo.get_active_run(live_run["run_id"])["status"] == "waiting"
    assert inspect_parent_terminal(agent, live_run["run_id"])["reason_code"] == "SCHEDULER_LEASE_ACTIVE"
