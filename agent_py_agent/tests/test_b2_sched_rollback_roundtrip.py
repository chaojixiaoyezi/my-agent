"""B2 sched A04: forward -> previous release (3db9d1300 export) -> forward round trip on one scheduler directory."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.scheduler import monitor_state
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)

# 3db9d1300 的可运行导出；不在本机时整文件跳过（发布验收机上必定存在）。
_LEGACY_EXPORT = Path(os.environ.get("MY_AGENT_B2_LEGACY_EXPORT", "/private/tmp/r9_run/b2_sa/src_3db9d1300"))
_OWNER = dict(owner_provider="feishu", owner_kind="user", owner_id="b2-roundtrip", default_timezone="UTC")

_LEGACY_PHASE = r'''
import json, sys
from pathlib import Path
import agent_py_agent
from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish
from agent_py_agent.agent.scheduler.monitor_state import _RUNTIME_FIELDS
root, job_id, owner = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
repo = SchedulerRepository(root, **owner)
for _ in range(200):
    if repo.maintain_history_index().get("complete"):
        break
job = repo.get_job(job_id)
rules = [{k: v for k, v in rule.items() if k not in _RUNTIME_FIELDS} for rule in job["rules"]]
rules[0]["name"] = "edited-by-previous-release"
repo.update_job(job_id, patch={"rules": rules}, expected_version=job["version"], now=1050.0)
finished = []
for run in repo.reserve_due_runs(now=1060.0):
    claim = repo.claim_run(str(run["run_id"]), lease_seconds=60, now=1061.0)
    repo.mark_run_running(str(claim["run_id"]), str(claim["claim_id"]), now=1062.0)
    repo.finish_run(str(claim["run_id"]), str(claim["claim_id"]), SchedulerRunFinish(status="done", now=1063.0))
    finished.append(str(claim["run_id"]))
for _ in range(200):
    if repo.maintain_history_index().get("complete"):
        break
rows, errors = repo.history(limit=20)
print(json.dumps({"file": agent_py_agent.__file__, "finished": finished, "history": [r["run_id"] for r in rows],
                  "errors": errors, "job": repo.get_job(job_id)}))
'''


def _drain(repo: SchedulerRepository) -> None:
    for _ in range(200):
        if repo.maintain_history_index()["complete"]:
            return
    pytest.fail("history index did not complete")


def _run_once(repo: SchedulerRepository, at: float) -> list[str]:
    finished = []
    for run in repo.reserve_due_runs(now=at):
        claim = repo.claim_run(str(run["run_id"]), lease_seconds=60, now=at + 1)
        repo.mark_run_running(str(claim["run_id"]), str(claim["claim_id"]), now=at + 2)
        repo.finish_run(str(claim["run_id"]), str(claim["claim_id"]), SchedulerRunFinish(status="done", now=at + 3))
        finished.append(str(claim["run_id"]))
    return finished


def _edit_rule(repo: SchedulerRepository, job_id: str, now: float, **changes) -> None:
    job = repo.get_job(job_id)
    base = job if job.get("rules") is not None else monitor_state.update_monitor(dict(job), {}, now)
    rules = [{k: v for k, v in rule.items() if k not in monitor_state._RUNTIME_FIELDS} for rule in base["rules"]]
    rules[0].update(changes)
    repo.update_job(job_id, patch={"rules": rules}, expected_version=job["version"], now=now)


@pytest.mark.skipif(not (_LEGACY_EXPORT / "agent_py_agent").is_dir(), reason="3db9d1300 export not present")
def test_forward_previous_release_forward_round_trip_keeps_markers_and_rule_edits(tmp_path):
    root = tmp_path / "scheduler"
    repo = SchedulerRepository(root, **_OWNER)
    job, _created = repo.create_job(SchedulerJobCreateRequest(
        name="roundtrip", prompt="original", thread_id="thread-rt", source_task_id="task-rt",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
        skill_refs=[], source_request_id="req:rt", now=900.0))
    job_id = str(job["job_id"])
    _edit_rule(repo, job_id, 950.0, prompt="edited-by-forward")
    forward_first = _run_once(repo, 1000.0)
    _drain(repo)
    assert len(forward_first) == 1

    env = {**os.environ, "PYTHONPATH": str(_LEGACY_EXPORT), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-c", _LEGACY_PHASE, str(root), job_id, json.dumps(_OWNER)],
                          env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    legacy = json.loads(done.stdout.strip().splitlines()[-1])
    assert legacy["file"].startswith(str(_LEGACY_EXPORT)), legacy["file"]
    assert len(legacy["finished"]) == 1
    # 旧版本能读本版本写下的标记与规则编辑，没有 10 columns vs 6 values。
    assert set(forward_first) | set(legacy["finished"]) <= set(legacy["history"])
    assert legacy["job"]["rules"][0]["prompt"] == "edited-by-forward"

    repo = SchedulerRepository(root, **_OWNER)
    _drain(repo)
    loaded = repo.get_job(job_id)
    assert loaded["rules"][0]["name"] == "edited-by-previous-release"
    assert loaded["rules"][0]["prompt"] == "edited-by-forward"
    _edit_rule(repo, job_id, 1100.0, prompt="edited-again-by-forward")
    forward_again = _run_once(repo, 1120.0)
    _drain(repo)
    rows, errors = repo.history(limit=20)
    assert "SCHEDULER_HISTORY_INDEX_INCOMPLETE" not in errors
    assert set(forward_first) | set(legacy["finished"]) | set(forward_again) <= {row["run_id"] for row in rows}
    final = repo.get_job(job_id)["rules"][0]
    assert (final["name"], final["prompt"]) == ("edited-by-previous-release", "edited-again-by-forward")
    assert (root / "history.index.v2.sqlite3").is_file()
