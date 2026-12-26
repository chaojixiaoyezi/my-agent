"""不同管理员入口对本机和飞书轮次执行同一套清理资格核验。"""
import json
import subprocess
import sys
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
from agent_py_agent.agent.scheduler.repository import ARCHIVED_CANCEL_RETRY_LIMIT_COUNT
from agent_py_agent.agent.tooling import process_registry
from agent_py_agent.tests.test_scheduler_cancel_resource_settlement import _cooperative_round
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case
from agent_py_agent.tests.test_scheduler_str3_review import _prepare
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _admin_chat_run_params,
    _governance,
)


@pytest.mark.parametrize("admin_entry", OWNERS)
@pytest.mark.parametrize(("case", "blocked_reason"), (
    ("live-child", "CHILD_RUNNER_STILL_ALIVE"),
    ("missing-link-live-claim", "SCHEDULER_CLAIM_LIVE_OR_UNKNOWN"),
    ("unreadable-link", "SCHEDULED_TASK_UNREADABLE"),
    ("old-round", None),
))
def test_scoped_cleanup_uses_same_eligibility_as_local(tmp_path, admin_entry, case, blocked_reason, monkeypatch):
    now = time.time()
    for owner in OWNERS:
        root = tmp_path / owner
        with ExitStack() as stack:
            runner = stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, start_new_session=True,
            ))
            stack.callback(runner.stdin.close)
            with monkeypatch.context() as older:
                if case == "old-round":
                    older.setattr(time, "time", lambda: now - 2 * 86400)
                agent, repo, job, run, _child, clock, current = _cooperative_round(root, owner, runner, monkeypatch)
            run_id = run["run_id"]
            if case != "live-child":
                runner.stdin.close()
                runner.wait(timeout=10)
                monkeypatch.setattr(process_registry, "_owned_group_has_live_members", lambda _group, _deadline: None)
            if case == "old-round":
                archived = repo.effect_run(run_id)
                assert now - max(archived[key] for key in ("ended_at", "cancel_requested_at", "updated_at")) > 86400
            for _ in range(ARCHIVED_CANCEL_RETRY_LIMIT_COUNT + 4):
                _prepare(agent, clock, current)
            check = repo.get_job(job["job_id"])["cancel_cleanup_checks"][run_id]
            assert check["outcome"] == "unknown" and time.time() - check["outcome_at"] < 86400
            store = agent.conversation_store
            if case in {"missing-link-live-claim", "unreadable-link"}:
                task_path = store.storage.task_path(run_id)
                assert store.tasks.load(run_id).status == "cancelled"
                if case == "unreadable-link":
                    task_path.write_text("{", encoding="utf-8")
                    assert store.tasks.load_report(run_id)[1]
                else:
                    task_path.unlink()
                    assert store.tasks.load_report(run_id) == (None, None)
                    thread_id = run["thread_id"]
                    lane = detached_task_claim_scope_id(thread_id, run_id) if owner == "feishu-user" else ""
                    claim = store.claims.acquire({"thread_id": thread_id, "task_id": run_id,
                                                  "claim_scope_id": lane, "reason": "scheduled_job_due",
                                                  "lease_seconds": 300})
                    assert claim is not None
                    stack.callback(store.claims.finish, {"thread_id": thread_id, "claim_scope_id": lane,
                                                        "claim_id": claim["claim_id"], "status": "cancelled"})

            args = {"action": "settle_stale_attempts", "admin_authorized": True,
                    "older_than_days": 1 if case == "old-round" else 0}
            admin = agent
            if owner == "feishu-user":
                admin, *_ = local_case(root)
                args.update(owner_id=agent.home_paths.owner_id, run_ids=[run_id])
            entry = "tui" if admin_entry == "tui-local-main" else "bound_admin_feishu"
            admin._current_run_params = _admin_chat_run_params(admin, entry)
            outcome = _governance(admin, args)
            after = repo.get_job(job["job_id"])["cancel_cleanup_checks"][run_id]
            if blocked_reason:
                if case == "live-child":
                    assert runner.poll() is None
                assert after == check, (owner, outcome.output)
                rows = json.loads(outcome.output)["scheduler_cancellations"]
                assert len(rows) == 1 and rows[0]["reason_code"] == blocked_reason
                assert rows[0]["settled"] is False
                row = rows[0]
                assert row["run_id"] == run_id and row["job_id"] == job["job_id"]
                assert row["status"] == "unknown" and row["age_seconds"] >= 0
                assert "next_call" not in row and run_id in row["hint"] and "原因码" not in row["hint"]
                if owner == "feishu-user":
                    assert not outcome.ok and outcome.next_action == row["hint"]
                assert repo.get_job(job["job_id"])["cancel_cleanup_checks"][run_id] == check
            else:
                assert outcome.ok, (owner, outcome.output)
                assert after["admin_acknowledged_at"] >= now
                row, = json.loads(outcome.output)["scheduler_cancellations"]
                assert row["settled"] and row["settlement"]["cleanup_outcome"] == "unknown"
                confirmed_at = after["admin_acknowledged_at"]
                assert row["settlement"]["settled_at"] == confirmed_at
                with monkeypatch.context() as later:
                    later.setattr(time, "time", lambda: confirmed_at + 3600)
                    repeat = _governance(admin, args)
                assert repeat.ok and "tool-recovery" not in repeat.render_for_prompt()
                payload = json.loads(repeat.output)
                previous, = payload["scheduler_cancellations"]
                assert previous["reason_code"] == "SCHEDULER_ROUND_CLEANUP_ACKNOWLEDGED", repeat.output
                assert not previous["settled"] and previous["settlement"]["cleanup_outcome"] == "unknown"
                assert repo.get_job(job["job_id"])["cancel_cleanup_checks"][run_id] == after
                assert "next_call" not in previous and not repeat.next_action and "next_action" not in payload
                assert "之前已确认，本次无新操作。" in previous["hint"]
                assert "清理结果仍未知。" in previous["hint"] and "未结清" not in previous["hint"]
                assert previous["settlement"]["settled_at"] == confirmed_at

                filtered = _governance(admin, {**args, "older_than_days": 10})
                report = json.loads(filtered.output)
                skipped, = report["scheduler_cancellations"]
                assert skipped["reason_code"] == "OLDER_THAN_FILTER" and skipped["run_id"] == run_id
                assert not skipped["settled"] and not skipped["eligible"] and "settlement" not in skipped
                assert repo.get_job(job["job_id"])["cancel_cleanup_checks"][run_id] == after
                assert skipped["hint"] == "不在本次筛选范围，本次未核对确认状态。"
                assert not filtered.next_action and "next_action" not in report and "next_call" not in skipped
                assert filtered.ok and "tool-recovery" not in filtered.render_for_prompt()
