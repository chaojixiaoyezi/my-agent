"""S3 运行归属：收尾零开销（finish_run 与基线相同）、owner 留存维护补抽（local/main 与飞书 scoped owner）、幂等、查询合同。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.assets import asset_usage, usage_store
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

BASE = time.time() - 2 * 86400


def _owners(tmp_path):
    root = tmp_path / "home"
    local = ensure_my_agent_home(root)
    feishu = home_paths_with_owner(home_paths(root), ensure_owner_home(root, OwnerIdentity("feishu", "user", "ou_s3_usage")))
    return {"local": local, "feishu": feishu}


def _repository(home):
    return SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
                               owner_id=home.owner_id, default_timezone="UTC")


def _job(repo, name="job50"):
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt="巡检", thread_id=f"thread-{name}", source_request_id=f"req-{name}",
        schedule={"kind": "every", "every_seconds": 1200, "anchor_at": BASE - 600, "timezone": "UTC"}, now=BASE - 600))
    return job["job_id"]


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _write_calls(home, run_id, start, calls, first=0):
    index = home.owner_home_dir / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    with index.open("a", encoding="utf-8") as handle:
        for position, (command, exit_code) in enumerate(calls, first):
            handle.write(json.dumps({
                "kind": "tool_call", "tool": "run_command", "call_id": f"{run_id}-c{position}", "task_id": run_id,
                "run_id": f"arun-{run_id}", "parameters": {"command": command},
                "tool_process": {"exit_code": exit_code}, "created_at": _iso(start + 1 + position)}) + "\n")


def _round(repo, home, job_id, start, calls, *, seconds=97.0, status="done"):
    run = repo.reserve_manual_run(job_id, now=start - 2)
    claim = repo.claim_run(run["run_id"], lease_seconds=900, now=start - 1)
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=start)
    _write_calls(home, run["run_id"], start, calls)
    repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status=status, now=start + seconds))
    return run["run_id"]


EXIT10 = [("cd monitor && bash run_round.sh", 10), ("python3 - <<'EOF'\nprint('a')\nEOF", 0),
          ("cd monitor && bash run_round.sh", 10), ("cat monitor/ROUND_PROCEDURE.md", 0), ("ls pending | wc -l", 0)]
EXIT0 = [("cd monitor && bash run_round.sh", 0), ("git status", 0)]


def _rows(home, sql, args=()):
    with closing(sqlite3.connect(usage_store.usage_db_path(home.owner_home_dir))) as conn:
        return conn.execute(sql, args).fetchall()


def _safe_retention(monkeypatch):
    monkeypatch.setattr(owner_maintenance, "apply_owner_retention",
                        lambda *args, **kwargs: MemoryRetentionReport(applied=True, actions=(), errors=(), isolated_errors=()))


def test_owner_retention_sweeps_feishu_scoped_owner_and_local_main(tmp_path, monkeypatch):
    _safe_retention(monkeypatch)
    owners = _owners(tmp_path)
    jobs = {}
    for name, home in owners.items():
        repo = _repository(home)
        jobs[name] = _job(repo)
        _round(repo, home, jobs[name], BASE, EXIT10, seconds=278)
        _round(repo, home, jobs[name], BASE + 1200, EXIT0, seconds=97)
        # 收尾不写使用账：首次维护前不存在数据库文件。
        assert not usage_store.usage_db_path(home.owner_home_dir).exists()
    for name, home in owners.items():
        result = owner_maintenance.run_owner_retention_if_due(home, now=BASE + 4000, include_global_indexes=False)
        marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
        assert result.ran and marker["asset_usage"]["executed"] is True, (name, marker["asset_usage"])
        usage = asset_usage.monitor_usage(home.owner_home_dir, jobs[name], now=BASE + 4000)
        assert usage["rounds"] == 2 and usage["coverage"]["rounds_extracted"] == 2, (name, usage)
        keys = {item["key"]: item for item in usage["by_outcome"]}
        assert keys["exit_10"]["rounds"] == keys["exit_0"]["rounds"] == 1 and keys["done"]["rounds"] == 2
        assert keys["exit_10"]["avg_seconds"] == 278.0 and keys["exit_10"]["avg_tool_calls"] == 5.0
        assert usage["same_round_retries"] == 1
        assert usage["command_mix"] == {"fixed_script": round(3 / 7, 4), "adhoc_inline": round(1 / 7, 4),
                                        "template": round(3 / 7, 4)}


def test_closeout_writes_nothing_history_catch_up_finds_round_and_reextraction_is_idempotent(tmp_path):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    job_id = _job(repo)
    _round(repo, home, job_id, BASE, EXIT10)
    first = usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    assert first["rounds"] == 1 and first["partial"] is False
    run_id = _round(repo, home, job_id, BASE + 1200, EXIT10, status="failed")
    # 表已存在也不在收尾登记：finish_run 与基线逐字节相同，这一轮只由下一次维护按调度历史续读找到。
    assert _rows(home, "SELECT count(*) FROM usage_rounds WHERE run_id=?", (run_id,)) == [(0,)]
    assert asset_usage.monitor_usage(home.owner_home_dir, job_id, now=BASE + 1400)["rounds"] == 1
    usage_store.run_owner_usage_maintenance(home, now=BASE + 1800)
    assert _rows(home, "SELECT coverage,status FROM usage_rounds WHERE run_id=?", (run_id,)) == [("complete", "failed")]
    counts = lambda: (_rows(home, "SELECT count(*) FROM usage_invocations")[0][0],  # noqa: E731
                      _rows(home, "SELECT sum(count) FROM run_asset_usage")[0][0],
                      _rows(home, "SELECT count(*) FROM usage_rounds")[0][0])
    before = counts()
    with closing(sqlite3.connect(usage_store.usage_db_path(home.owner_home_dir))) as conn, conn:
        conn.execute("UPDATE usage_rounds SET coverage='pending'")
        conn.execute("DELETE FROM usage_state WHERE key='history_cursor'")
    usage_store.run_owner_usage_maintenance(home, now=BASE + 2400)
    usage_store.run_owner_usage_maintenance(home, now=BASE + 2400)
    assert counts() == before == (10, 10, 2)
    assert [item["exit_code"] for item in asset_usage.round_invocations(home.owner_home_dir, run_id)] == [10, 0, 10, 0, 0]


def test_no_scheduler_history_creates_nothing(tmp_path):
    home = _owners(tmp_path)["local"]
    assert usage_store.run_owner_usage_maintenance(home, now=BASE)["reason"] == "no_scheduler_history"
    assert not usage_store.usage_db_path(home.owner_home_dir).exists()
    assert asset_usage.monitor_usage(home.owner_home_dir, "job_x", now=BASE)["rounds"] == 0
    assert asset_usage.observed_refs(home.owner_home_dir, "job_x", now=BASE) == []
    assert asset_usage.round_invocations(home.owner_home_dir, "srun_x") == []


def test_fingerprint_hits_runner_mirror_and_query_shapes(tmp_path):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor, RuntimeSummary
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.workflows.run_summary_index import RunSummaryIndex

    home = _owners(tmp_path)["local"]
    workspace = tmp_path / "ws"
    (workspace / "monitor").mkdir(parents=True)
    code = "#!/bin/sh\nexit 10\n"
    (workspace / "monitor" / "run_round.sh").write_text(code, encoding="utf-8")
    ScriptStore(home.owner_home_dir).save_script(AssetDescriptor("run_round", "script", "run_round"), code)
    repo = _repository(home)
    job_id = _job(repo)
    calls = [(f"cd {workspace}/monitor && bash run_round.sh", 10), (f"bash {workspace}/monitor/run_round.sh", 10)]
    run_id = _round(repo, home, job_id, BASE, calls)
    RunSummaryIndex(home.owner_home_dir).ingest("script", "run_round", RuntimeSummary(), {}, [{
        "run_id": "r-runner-1", "run_at": _iso(BASE + 50), "status": "succeeded", "duration_ms": 10, "last_error": ""}])
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    script = asset_usage.asset_usage(home.owner_home_dir, "script", "run_round", now=BASE + 600)
    assert script["fingerprint_hits"] == 2 and script["runs"] == 3 and script["failures"] == 2
    assert script["by_monitor"] == [{"monitor": {"kind": "monitor", "id": job_id}, "runs": 2}]
    refs = asset_usage.observed_refs(home.owner_home_dir, job_id, now=BASE + 600)
    assert {"kind": "script", "id": "run_round", "fingerprint": None, "label": "run_round.sh", "rule_id": "",
            "count": 2, "rounds": 1} in refs
    assert all(set(item) == {"kind", "id", "fingerprint", "label", "rule_id", "count", "rounds"} for item in refs)
    rounds = asset_usage.fingerprint_rounds(home.owner_home_dir, job_id, now=BASE + 600)
    assert set(rounds[0]) == {"fingerprint", "kind", "path", "content_sha256", "asset_id", "rounds", "occurrences",
                              "sample_run_ids", "first_seen", "last_seen", "label"}
    assert rounds[0]["asset_id"] == "run_round" and rounds[0]["sample_run_ids"] == [run_id]
    assert rounds[0]["label"] == "run_round.sh"
    steps = asset_usage.round_invocations(home.owner_home_dir, run_id)
    assert set(steps[0]) == {"kind", "fingerprint", "path", "content_sha256", "args", "exit_code", "started_at", "asset_id"}
    assert [step["asset_id"] for step in steps] == ["run_round", "run_round"]


@pytest.mark.parametrize("window", [0, 91, True, 7.0])
def test_window_days_outside_contract_is_rejected(tmp_path, window):
    with pytest.raises(ValueError, match="INVALID_SCHEMA"):
        asset_usage.monitor_usage(tmp_path, "job", window_days=window)
    with pytest.raises(ValueError, match="ASSET_KIND_INVALID"):
        asset_usage.asset_usage(tmp_path, "datasource", "x")


def test_unparseable_round_is_isolated_and_foreign_run_ids_in_commands_do_not_hide_rows(tmp_path, monkeypatch):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    job_id = _job(repo)
    good = _round(repo, home, job_id, BASE, [])
    bad = _round(repo, home, job_id, BASE + 1200, [("echo poison", 0)])
    foreign = "srun_" + "0" * 32
    # 命令文本里的其它 srun 编号排在 task_id 之前：预筛必须看整行全部命中。
    with (home.owner_home_dir / "blobs" / "tool_outputs" / "index.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"parameters": {"command": f"grep {foreign} log.txt"}, "kind": "tool_call",
                                 "tool": "run_command", "call_id": "c-x", "task_id": good,
                                 "tool_process": {"exit_code": 2 ** 40}, "created_at": _iso(BASE + 5)}) + "\n")
    real = usage_store.classify_shell_call

    def classify(command, **options):
        if "poison" in command:
            raise RuntimeError("unparseable")
        return real(command, **options)

    monkeypatch.setattr(usage_store, "classify_shell_call", classify)
    assert usage_store.run_owner_usage_maintenance(home, now=BASE + 3000)["partial"] is False
    assert _rows(home, "SELECT run_id,coverage,tool_calls FROM usage_rounds ORDER BY ended_at") == [
        (good, "complete", 1), (bad, "error", 0)]
    assert [step["exit_code"] for step in asset_usage.round_invocations(home.owner_home_dir, good)] == [None]
    assert asset_usage.monitor_usage(home.owner_home_dir, job_id, now=BASE + 3000)["coverage"] == {
        "rounds_extracted": 1, "rounds_pending": 0, "rounds_without_calls": 1}


def test_one_pass_pages_through_dense_history_until_now(tmp_path):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    job_id = _job(repo)
    run_ids = [_round(repo, home, job_id, BASE + index * 1200, EXIT0) for index in range(7)]
    # 一页只容 2 行：同一拍内必须逐页读到当前时刻，不能只处理第一个窗口就报告完成。
    result = usage_store.run_owner_usage_maintenance(home, now=BASE + 9000, history_page=2)
    assert (result["rounds"], result["partial"]) == (7, False), result
    assert _rows(home, "SELECT count(*) FROM usage_rounds WHERE coverage='complete'")[0][0] == len(run_ids)


def test_retention_drops_detail_after_31_days_and_rounds_after_92_days(tmp_path):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    job_id = _job(repo)
    run_id = _round(repo, home, job_id, BASE, EXIT10, seconds=278)
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    detail = lambda: (_rows(home, "SELECT count(*) FROM usage_invocations")[0][0],  # noqa: E731
                      _rows(home, "SELECT count(*) FROM run_asset_usage WHERE kind='fingerprint'")[0][0])
    assert detail()[0] == 5 and detail()[1] > 0
    later = BASE + 40 * 86400
    with usage_store.usage_connection(home.owner_home_dir) as conn:
        assert usage_store.prune_usage(conn, now=later) > 0
        assert usage_store.prune_usage(conn, now=later) == 0
    # 明细删掉后轮次聚合仍在：90 天窗口的轮次统计不变，单轮调用序列为空。
    assert detail() == (0, 0)
    usage = asset_usage.monitor_usage(home.owner_home_dir, job_id, window_days=90, now=later)
    assert usage["rounds"] == 1 and usage["same_round_retries"] == 1
    assert {item["key"] for item in usage["by_outcome"]} == {"done", "exit_10"}
    assert asset_usage.round_invocations(home.owner_home_dir, run_id) == []
    with usage_store.usage_connection(home.owner_home_dir) as conn:
        usage_store.prune_usage(conn, now=BASE + 100 * 86400)
    assert _rows(home, "SELECT count(*) FROM usage_rounds")[0][0] == 0
    assert _rows(home, "SELECT count(*) FROM run_asset_usage")[0][0] == 0
