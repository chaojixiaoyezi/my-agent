"""S3 R1：按 owner 的使用账高频刷新（Gateway 调度历史片与独立 CLI 入口）、按需抽取 extract_rounds_now、工具索引增量扫描。

local/main 与飞书 scoped owner 同口径；大索引只读新追加字节，压缩换名/原地改写/截断时整份重扫一次。
"""
from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import usage_store
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.settings.capability_config import CapabilityConfig
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_asset_usage_store import (
    BASE,
    EXIT0,
    EXIT10,
    _job,
    _owners,
    _repository,
    _round,
    _rows,
    _safe_retention,
    _write_calls,
)


def _index(home):
    return home.owner_home_dir / "blobs" / "tool_outputs" / "index.jsonl"


def _noise(home, rows, *, task="task_chat"):
    path = _index(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for number in range(rows):
            handle.write(json.dumps({"kind": "tool_call", "tool": "write_file", "call_id": f"{task}-{number}",
                                     "task_id": task, "parameters": {"path": "notes/x.md", "content": "x" * 2000},
                                     "created_at": "2026-12-01T00:00:00+00:00"}) + "\n")


def _clock(monkeypatch, start):
    """使用账的墙钟（扫描标记时刻）改由测试推进；截止时刻仍用真实单调时钟。"""
    clock = [float(start)]
    monkeypatch.setattr(usage_store, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    return clock


def _scan_spy(monkeypatch):
    reads = []
    real = usage_store._scan_index_rows

    def scan(descriptor, start, size, wanted, **options):
        reads.append((start, size))
        return real(descriptor, start, size, wanted, **options)

    monkeypatch.setattr(usage_store, "_scan_index_rows", scan)
    return reads


def _running(repo, home, job_id, start, calls):
    run = repo.reserve_manual_run(job_id, now=start - 2)
    claim = repo.claim_run(run["run_id"], lease_seconds=900, now=start - 1)
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=start)
    _write_calls(home, run["run_id"], start, calls)
    return run["run_id"], claim["claim_id"]


@pytest.mark.parametrize("owner", ["local", "feishu"])
def test_refresh_is_gated_per_owner_by_its_own_stamp(tmp_path, owner):
    owners = _owners(tmp_path)
    home, other = owners[owner], owners["feishu" if owner == "local" else "local"]
    for item in (home, other):
        repo = _repository(item)
        _round(repo, item, _job(repo), BASE, EXIT10, seconds=278)
    first = usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 600)
    assert first["executed"] is True and first["rounds"] == 1, first
    assert usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 1499) == {
        "executed": False, "reason": "not_due"}
    # 另一个 owner 的戳独立：同一时刻照样到期。
    assert usage_store.refresh_owner_usage_if_due(other, interval_seconds=900, now=BASE + 1499)["executed"] is True
    assert usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 1500)["executed"] is True
    # 墙钟回拨不会把戳卡死在未来。
    assert usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE)["executed"] is True
    assert _rows(home, "SELECT payload FROM usage_state WHERE key='refresh'") == [(json.dumps({"at": float(BASE)}),)]


def test_refresh_disabled_or_without_history_writes_nothing(tmp_path):
    owners = _owners(tmp_path)
    for value in (0, -5, None, True, "900"):
        assert usage_store.refresh_owner_usage_if_due(owners["local"], interval_seconds=value, now=BASE) == {
            "executed": False, "reason": "disabled"}
    assert usage_store.refresh_owner_usage_if_due(owners["feishu"], interval_seconds=900, now=BASE) == {
        "executed": False, "reason": "no_scheduler_history"}
    for home in owners.values():
        assert not usage_store.usage_db_path(home.owner_home_dir).exists()


def test_refresh_reuses_the_five_second_pass_budget_and_resumes_a_partial_pass(tmp_path, monkeypatch):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    job_id = _job(repo)
    run_ids = [_round(repo, home, job_id, BASE + index * 1200, EXIT0) for index in range(3)]
    budgets = []
    real = usage_store.run_owner_usage_maintenance

    def spy(target, **options):
        budgets.append(options.get("max_seconds"))
        return real(target, **options)

    monkeypatch.setattr(usage_store, "run_owner_usage_maintenance", spy)
    starved = usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 4000, max_seconds=0.0)
    assert (starved["executed"], starved["partial"], starved["rounds"]) == (True, True, 0), starved
    assert usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 4100)["reason"] == "not_due"
    done = usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 4900)
    assert (done["partial"], done["rounds"]) == (False, 3), done
    assert budgets == [0.0, 5.0]
    assert _rows(home, "SELECT count(*) FROM usage_rounds WHERE coverage='complete'") == [(len(run_ids),)]


def test_refresh_failure_is_isolated_and_still_waits_for_the_next_interval(tmp_path, monkeypatch, caplog):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    _round(repo, home, _job(repo), BASE, EXIT10)

    def broken(*args, **kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(usage_store, "run_owner_usage_maintenance", broken)
    with caplog.at_level("WARNING", logger=usage_store.__name__):
        failed = usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 600)
    assert failed == {"executed": False, "reason": "asset_usage_unavailable", "error_type": "RuntimeError"}
    assert "ASSET_USAGE_REFRESH_FAILED error_type=RuntimeError" in caplog.text
    assert usage_store.refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 700)["reason"] == "not_due"


def test_refresh_interval_comes_from_capability_settings(tmp_path):
    assert CapabilityConfig().asset_usage_refresh_seconds == 900
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    _round(repo, home, _job(repo), BASE, EXIT0)
    config = tmp_path / "capability_config.yaml"
    config.write_text("asset_usage_refresh_seconds: 0\n", encoding="utf-8")
    agent = SimpleNamespace(root=tmp_path, capability_config_path=str(config))
    assert owner_maintenance.refresh_owner_asset_usage(agent, home, now=BASE + 600)["reason"] == "disabled"
    config.write_text("asset_usage_refresh_seconds: 60\n", encoding="utf-8")
    assert owner_maintenance.refresh_owner_asset_usage(agent, home, now=BASE + 600)["executed"] is True
    assert owner_maintenance.refresh_owner_asset_usage(agent, home, now=BASE + 659)["reason"] == "not_due"
    assert owner_maintenance.refresh_owner_asset_usage(agent, home, now=BASE + 660)["executed"] is True


def _controller(agent):
    controller = object.__new__(gateway_loops._GatewayOwnerMaintenanceController)
    controller._base_agent = agent
    controller._scheduler_history_observed = OrderedDict()
    controller.interval = 60.0
    return controller


def test_gateway_history_slice_refreshes_local_main_and_feishu_owner_once_per_interval(tmp_path, monkeypatch):
    owners = _owners(tmp_path)
    jobs = {}
    for name, home in owners.items():
        repo = _repository(home)
        jobs[name] = _job(repo)
        _round(repo, home, jobs[name], time.time() - 3600, EXIT10)
    passes = []
    real = usage_store.run_owner_usage_maintenance
    monkeypatch.setattr(usage_store, "run_owner_usage_maintenance",
                        lambda target, **options: passes.append(target.owner_id) or real(target, **options))
    controller = _controller(SimpleNamespace(root=tmp_path, capability_config_path=str(tmp_path / "missing.yaml")))
    for _tick in range(3):
        for home in owners.values():
            assert controller._advance_scheduler_history(home) is False
    assert passes == [owners["local"].owner_id, owners["feishu"].owner_id]
    for name, home in owners.items():
        assert _rows(home, "SELECT job_id,coverage,tool_calls FROM usage_rounds") == [(jobs[name], "complete", 5)]


def test_gateway_history_slice_skips_the_refresh_during_startup_grace(tmp_path, monkeypatch):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    _round(repo, home, _job(repo), time.time() - 3600, EXIT0)
    calls = []
    monkeypatch.setattr(usage_store, "run_owner_usage_maintenance", lambda target, **options: calls.append(target))
    controller = _controller(None)
    controller._startup_started_at = time.monotonic()
    controller._advance_scheduler_history(home)
    assert calls == [] and not usage_store.usage_db_path(home.owner_home_dir).exists()
    controller._startup_started_at = time.monotonic() - gateway_loops.STARTUP_GRACE_WINDOW_SECONDS
    controller._advance_scheduler_history(home)
    assert calls == [home]


def test_gateway_history_slice_survives_a_failing_refresh(tmp_path, monkeypatch):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    _round(repo, home, _job(repo), time.time() - 3600, EXIT0)

    def broken(*args, **kwargs):
        raise OSError("usage store unavailable")

    monkeypatch.setattr(usage_store, "run_owner_usage_maintenance", broken)
    controller = _controller(None)
    assert controller._advance_scheduler_history(home) is False
    assert controller._scheduler_history_observed[home.owner_home_dir].checkpoint.complete


def test_cli_owner_maintenance_entry_refreshes_without_waiting_for_daily_retention(tmp_path, monkeypatch):
    _safe_retention(monkeypatch)
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    job_id = _job(repo)
    _round(repo, home, job_id, BASE, EXIT10)
    monkeypatch.setattr(owner_maintenance, "owner_maintenance_due", lambda *args, **kwargs: False)
    agent = SimpleNamespace(home_paths=home, root=tmp_path, capability_config_path=str(tmp_path / "missing.yaml"))
    assert owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=BASE + 600) is None
    assert _rows(home, "SELECT coverage FROM usage_rounds") == [("complete",)]


@pytest.mark.parametrize("owner", ["local", "feishu"])
def test_extract_rounds_now_is_idempotent_and_reports_unfinished_and_unknown_runs(tmp_path, owner):
    home = _owners(tmp_path)[owner]
    repo = _repository(home)
    job_id = _job(repo)
    done = _round(repo, home, job_id, BASE, EXIT10, seconds=278)
    running, _claim = _running(repo, home, job_id, BASE + 1200, EXIT0)
    unknown, malformed = "srun_" + "f" * 32, "srun_not_a_run"
    first = usage_store.extract_rounds_now(home, [done, running, unknown, malformed, done])
    assert first == {done: "complete", running: "not_finished", unknown: "not_found", malformed: "not_found"}
    stamp = _rows(home, "SELECT extracted_at,tool_calls FROM usage_rounds WHERE run_id=?", (done,))
    assert stamp[0][1] == 5
    # 再次调用不重写已抽取的轮次；owner 根目录路径与 home 对象同口径。
    again = usage_store.extract_rounds_now(home.owner_home_dir, [done, running])
    assert again == {done: "complete", running: "not_finished"}
    assert _rows(home, "SELECT extracted_at,tool_calls FROM usage_rounds WHERE run_id=?", (done,)) == stamp
    assert _rows(home, "SELECT count(*) FROM usage_invocations WHERE run_id=?", (done,)) == [(5,)]


def test_extract_rounds_now_over_budget_leaves_pending_for_maintenance(tmp_path):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    run_id = _round(repo, home, _job(repo), BASE, EXIT0)
    assert usage_store.extract_rounds_now(home, [run_id], budget_seconds=0) == {run_id: "pending"}
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    assert usage_store.extract_rounds_now(home, [run_id], budget_seconds=0) == {run_id: "complete"}


def test_incremental_scan_reads_only_new_bytes_and_still_finds_rows_written_before_the_cursor(tmp_path, monkeypatch):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    job_id = _job(repo)
    _noise(home, 700)
    clock = _clock(monkeypatch, BASE)
    reads = _scan_spy(monkeypatch)
    _round(repo, home, job_id, BASE, EXIT0)
    clock[0] = BASE + 600
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    assert reads == [(0, _index(home).stat().st_size)]
    first_mark = _index(home).stat().st_size
    # 第二轮开始后先写一半调用；期间另一轮结束并被维护抽取，标记前移到这半轮之后。
    long_run, claim = _running(repo, home, job_id, BASE + 2000, EXIT10[:2])
    _round(repo, home, _job(repo, name="job51"), BASE + 2100, EXIT0, seconds=50)
    clock[0] = BASE + 2400
    usage_store.run_owner_usage_maintenance(home, now=BASE + 2400)
    assert reads[-1][0] == first_mark - 64 * 1024
    _noise(home, 50)
    _write_calls(home, long_run, BASE + 2300, EXIT10[2:], first=2)
    repo.finish_run(long_run, claim, SchedulerRunFinish(status="done", now=BASE + 2600))
    clock[0] = BASE + 3600
    usage_store.run_owner_usage_maintenance(home, now=BASE + 3600)
    # 这一轮的前半段在最新标记之前：从"不晚于它开始时刻减余量"的旧标记起读，不从头读、也不漏行。
    assert reads[-1][0] == first_mark - 64 * 1024
    assert _rows(home, "SELECT tool_calls,first_exit FROM usage_rounds WHERE run_id=?", (long_run,)) == [(5, 10)]
    state = json.loads(_rows(home, "SELECT payload FROM usage_state WHERE key='index_marks'")[0][0])
    marks = state["blobs/tool_outputs/index.jsonl"]["marks"]
    assert [mark[0] for mark in marks] == [BASE + 600, BASE + 2400, BASE + 3600]
    assert marks[-1][1] == _index(home).stat().st_size


@pytest.mark.parametrize("change", ["rotated", "rewritten", "truncated"])
def test_rotation_rewrite_or_truncation_falls_back_to_one_full_rescan(tmp_path, monkeypatch, change):
    home = _owners(tmp_path)["feishu"]
    repo = _repository(home)
    job_id = _job(repo)
    _noise(home, 700)
    clock = _clock(monkeypatch, BASE)
    reads = _scan_spy(monkeypatch)
    _round(repo, home, job_id, BASE, EXIT0)
    clock[0] = BASE + 600
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    path = _index(home)
    if change == "rotated":
        # 压缩换名：热行写进新文件再原子替换，主索引换了 inode。
        replacement = path.with_name(".index.compact.tmp")
        replacement.write_bytes(path.read_bytes()[-200_000:].split(b"\n", 1)[1])
        os.replace(replacement, path)
    elif change == "rewritten":
        with path.open("r+b") as handle:
            handle.seek(path.stat().st_size - 3000)
            handle.write(b" " * 100)
    else:
        os.truncate(path, path.stat().st_size // 2 // 4096 * 4096)
        with path.open("ab") as handle:
            handle.write(b"\n")
    _noise(home, 600, task="task_after")
    run_id = _round(repo, home, job_id, BASE + 3000, EXIT10)
    clock[0] = BASE + 3600
    usage_store.run_owner_usage_maintenance(home, now=BASE + 3600)
    assert reads[-1] == (0, path.stat().st_size)
    assert _rows(home, "SELECT tool_calls FROM usage_rounds WHERE run_id=?", (run_id,)) == [(5,)]
    marks = json.loads(_rows(home, "SELECT payload FROM usage_state WHERE key='index_marks'")[0][0])
    entry = marks["blobs/tool_outputs/index.jsonl"]
    assert entry["id"] == [path.stat().st_dev, path.stat().st_ino] and len(entry["marks"]) == 1


def test_extract_rounds_now_never_scans_a_large_index_from_the_start(tmp_path, monkeypatch):
    home = _owners(tmp_path)["local"]
    repo = _repository(home)
    job_id = _job(repo)
    _noise(home, 700)
    clock = _clock(monkeypatch, BASE)
    reads = _scan_spy(monkeypatch)
    early = _round(repo, home, job_id, BASE, EXIT0)
    # 还没有扫描标记：需要整份扫描，按需抽取不读，留 pending 给维护拍。
    assert usage_store.extract_rounds_now(home, [early]) == {early: "pending"}
    assert reads == []
    clock[0] = BASE + 600
    usage_store.run_owner_usage_maintenance(home, now=BASE + 600)
    size = _index(home).stat().st_size
    late = _round(repo, home, job_id, BASE + 1800, EXIT10)
    clock[0] = BASE + 2200
    assert usage_store.extract_rounds_now(home, [late, early]) == {late: "complete", early: "complete"}
    assert reads[-1][0] == size - 64 * 1024
    assert _rows(home, "SELECT tool_calls FROM usage_rounds WHERE run_id=?", (late,)) == [(5,)]


def test_old_sealed_segments_are_skipped_by_name():
    floor = BASE
    day = time.strftime("%Y%m%d", time.gmtime(BASE - 5 * 86400))
    today = time.strftime("%Y%m%d", time.gmtime(BASE))
    assert usage_store._sealed_before(f"index.sealed-{day}-{day}-000001.jsonl", floor) is True
    assert usage_store._sealed_before(f"index.sealed-{day}-{today}-000002.jsonl", floor) is False
    assert usage_store._sealed_before("index.jsonl", floor) is False
