"""确认指定旧轮的证据不被默认倒序历史页替代。"""
import json
import subprocess
import sys
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.scheduler.repository import (
    ARCHIVED_CANCEL_RETRY_LIMIT_COUNT,
    SchedulerRunFinish,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests.test_scheduler_cancel_resource_settlement import _cooperative_round
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case
from agent_py_agent.tests.test_scheduler_str3_review import _prepare
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _admin_chat_run_params,
    _governance,
)


@pytest.mark.parametrize("owner", OWNERS)
def test_exact_round_evidence_survives_first_history_page(tmp_path, owner, monkeypatch):
    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True))
        stack.callback(runner.stdin.close)
        agent, repo, job, run, child, clock, current = _cooperative_round(tmp_path, owner, runner, monkeypatch)
        for _ in range(ARCHIVED_CANCEL_RETRY_LIMIT_COUNT + 4):
            _prepare(agent, clock, current)
        run_id = run["run_id"]
        job_id = job["job_id"]
        check = repo.get_job(job_id)["cancel_cleanup_checks"][run_id]
        # 按公开历史默认页长构造多出一页的完成轮次，每一轮都经实际预约、领取与归档。
        later = max(time.time(), repo.effect_run(run_id)["ended_at"]) + 1
        for index in range(51):
            item = repo.reserve_manual_run(job_id, now=later + index * 10)
            ready = item["dispatch_after"] + 1
            claim = repo.claim_run(item["run_id"], lease_seconds=300, now=ready)
            repo.finish_run(item["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=ready + 1))
        history = ScheduleTool(agent).execute({"action": "history", "job_id": job_id, "metadata_only": True})
        assert history.ok and len(json.loads(history.output)["runs"]) == 50 and run_id not in history.output
        args = {"action": "settle_stale_attempts", "admin_authorized": True, "older_than_days": 0}
        admin = agent
        if owner == "feishu-user":
            admin, *_ = local_case(tmp_path)
            args.update(owner_id=agent.home_paths.owner_id, run_ids=[run_id])
        admin._current_run_params = _admin_chat_run_params(admin, "tui")
        outcome = _governance(admin, args)
        row, = json.loads(outcome.output)["scheduler_cancellations"]
        assert row["reason_code"] == "CHILD_RUNNER_STILL_ALIVE" and row["child_run_id"] == child.id
        assert row["run_id"] == run_id and row["status"] == "unknown" and not row["settled"]
        assert "next_call" not in row and run_id in row["hint"] and "子代理进程仍在运行" in row["hint"]
        assert child.id in row["hint"] and runner.pid in row["alive_pids"]
        assert "history" not in outcome.next_action and runner.poll() is None
        assert repo.get_job(job_id)["cancel_cleanup_checks"][run_id] == check
