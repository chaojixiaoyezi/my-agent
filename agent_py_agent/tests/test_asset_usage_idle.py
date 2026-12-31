"""本地与飞书共用使用账。计数覆盖整拍维护和实际 SQLite 语句。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.assets.descriptor import RuntimeSummary
from agent_py_agent.agent.capability.skill_usage_ledger import record_skill_usage_events
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.workflows.run_summary_index import RunSummaryIndex
from agent_py_agent.tests import test_fr_monitor_run_pack as packing
from agent_py_agent.tests.test_asset_usage_skill_metrics import _event, _store
from agent_py_agent.tests.test_asset_usage_store import _iso, _job, _repository, _round
from agent_py_agent.tests.test_hist_fix1 import _tool_record
from agent_py_agent.tests.test_hist_fix1b import _account
from agent_py_agent.tests.test_hist_usage import _assets, _seed_usage
from agent_py_agent.tests.test_s4_5g_idle_floor import _fs_calls


def _home(root, provider):
    base = ensure_my_agent_home(root)
    if provider == "local":
        return base
    owner = OwnerIdentity.provider_user("feishu", "ou_synthetic")
    return home_paths_with_owner(base, ensure_owner_home(base.root, owner))


def _waiting(home, size, now, *, host=False):
    root = home.owner_home_dir
    (root / "tasks/2024-01-01").mkdir(parents=True)
    shared = root / "blobs/tool_outputs/index.jsonl"
    shared.parent.mkdir(parents=True, exist_ok=True)
    with usage.usage_connection(root) as db, shared.open("w", encoding="utf-8") as stream:
        for i in range(size):
            task = f"srun_{100000 + i:032x}"
            facts = usage.round_facts(dict(run_id=task, job_id="watch", status="done", use_llm=not host,
                                           started_at=now - i - 2, ended_at=now - i - 1))
            usage._insert_pending(db, facts, now=now)
            if i % 2:
                stream.write(json.dumps(dict(kind="tool_call", task_id=task, call_id="first", tool="run_command",
                                             parameters={"command": "pwd"}, created_at=now - i - 2)) + "\n")
    return shared


def _measure(home, now):
    sql = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(sql.append)
        return conn

    others = [thread for thread in threading.enumerate() if thread is not threading.current_thread()]
    with (patch.object(sqlite3, "connect", traced), _fs_calls(others) as files,
          patch.object(os, "pread", wraps=os.pread) as reads,
          patch.object(usage, "collect_round_calls", wraps=usage.collect_round_calls) as collect):
        start = time.perf_counter()
        result = usage.run_owner_usage_maintenance(home, now=now)
        elapsed = time.perf_counter() - start
    rounds = sum(len(call.args[1]) for call in collect.call_args_list)
    return (sum(files.values()) + reads.call_count, len(sql), rounds, round(elapsed, 4)), result


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("host", [True, False])
def test_two_looks(tmp_path, provider, host, capsys):
    now = time.time()
    results = []
    for size in (60, 600):
        home = _home(tmp_path / str(size), provider)
        _seed_usage(home, size // 60 * 5000, now)
        _waiting(home, size, now, host=host)
        passes = [_measure(home, now + offset) for offset in (0, 899, 900, 1800)]
        with capsys.disabled():
            print(provider, "宿主" if host else "待定位", size, [item[0] for item in passes])
        with usage.usage_connection(home.owner_home_dir) as db:
            counts = dict(db.execute("SELECT coverage,count(*) FROM usage_rounds WHERE job_id='watch' GROUP BY coverage"))
        results.append((size, passes, counts))
    for size, passes, counts in results:
        (first, opened), (early, waiting), (second, finished), (idle, last) = passes
        assert first[0] <= (5 if host else 70) * size and first[2] == size
        assert (opened["partial"], opened["rounds"]) == (not host, size if host else 0)
        assert waiting["partial"] == (not host) and not waiting["rounds"]
        assert early[0] <= 20 and early[2] == 0
        assert second[0] <= (20 if host else 70 * size) and second[2] == (0 if host else size)
        assert (finished["partial"], finished["rounds"]) == (False, 0 if host else size)
        assert idle[0] == early[0] and not idle[2] and not last["rounds"] and not last["partial"]
        assert counts == {"complete": size // 2, "no_calls": size // 2}
    assert results[0][1][-1][0][:3] == results[1][1][-1][0][:3]


def _old_rows(home, size, at, *, command="pwd"):
    # 20261226.3 的第一次部分落账只留下调用身份和派生明细，没有下一次的到期时间。
    root = home.owner_home_dir
    (root / "tasks/2024-01-01").mkdir(parents=True)
    scripts = usage._PassScripts(root)
    records = []
    with usage.usage_connection(root) as db:
        for i in range(size):
            task = f"srun_{100000 + i:032x}"
            facts = usage.round_facts(dict(run_id=task, job_id="watch", status="done",
                                           started_at=at - i - 2, ended_at=at - i - 1))
            usage._insert_pending(db, facts, now=at)
            _, call = usage._call_from_index_row(dict(kind="tool_call", task_id=task, call_id="first",
                                                     tool="run_command", parameters={"command": command},
                                                     created_at=at - i - 2), {task})
            records.append(usage.build_round_rows(facts, [call], scripts, now=at, coverage="pending"))
            usage._save_state(db, "lookup_retry:" + task,
                              {"reason": "incomplete_sources", "observations": usage._observations([call])})
        usage.write_round_rows(db, records)
    return task


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_previous_version_settles_from_stored_facts(tmp_path, provider, capsys):
    now = time.time()
    results = []
    for size in (150, 1500):
        home = _home(tmp_path / str(size), provider)
        root = home.owner_home_dir
        _seed_usage(home, size // 150 * 5000, now)
        old = _old_rows(home, size, now - 901)
        with usage.usage_connection(root) as db:
            db.executemany("INSERT INTO usage_skill_events(at,skill_id,event,task_id,task_key,version) "
                           "VALUES(?, 'review', ?, ?, ?, '')",
                           [(now, event, old, old) for event in ("host_injected", "executed", "manual_get")])
        cost, result = _measure(home, now)
        with capsys.disabled():
            print(provider, "旧账", size, cost, result["rounds"], result["partial"])
        results.append((root, old, size, cost, result))
    for root, old, size, cost, result in results:
        assert not cost[2] and (result["rounds"], result["calls"], result["partial"]) == (size, size, False)
        assert _account(root, old) == ("complete", 1, 1, 1)
        with usage.usage_connection(root) as db:
            assert not db.execute("SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'").fetchone()
            assert dict(db.execute("SELECT source,count FROM run_asset_usage WHERE run_id=? AND kind='skill'",
                                   (old,))) == {"active": 2, "carried": 1}
            assert db.execute("SELECT outcome FROM usage_skill_outcomes WHERE task_key=?", (old,)).fetchone()[0] == "helped"


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_saved_script_owner_survives_change_during_wait(tmp_path, provider):
    home, now = _home(tmp_path, provider), time.time()
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    path = _assets(root, "script", 200) / "item00001/main.py"
    old = _old_rows(home, 150, now, command=f"python3 {path}")
    with usage.usage_connection(root) as db:
        assert db.execute("SELECT asset_id FROM usage_invocations WHERE run_id=?", (old,)).fetchone()[0] == "item00001"
    path.write_text("print(999)\n")
    assert _measure(home, now + 899)[1]["partial"]
    assert _account(root, old)[0] == "pending"
    with patch.object(usage._PassScripts, "lookup", side_effect=AssertionError("旧账不得重查脚本登记")):
        cost, result = _measure(home, now + 900)
    assert result["rounds"] == 150 and cost[2] == 0
    with usage.usage_connection(root) as db:
        assert db.execute("SELECT count(*) FROM usage_invocations WHERE asset_id='item00001'").fetchone()[0] == 150


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_idle_still_mirrors_prunes_and_imports_new_history(tmp_path, provider):
    home, now = _home(tmp_path, provider), time.time()
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    assert _measure(home, now)[0][0] <= 20
    RunSummaryIndex(root).ingest("script", "monitor", RuntimeSummary(), {}, [
        {"run_id": "observed", "run_at": _iso(now - 1), "status": "succeeded", "duration_ms": 10, "last_error": ""}])
    assert _measure(home, now)[1]["runner"]["copied"] == 1
    with usage.usage_connection(root) as db:
        db.execute("UPDATE run_asset_usage SET ended_at=? WHERE run_id='summary:observed'", (now - 93 * 86400,))
        db.execute("UPDATE usage_skill_events SET sequence=-sequence")
    assert _measure(home, now)[1]["pruned"] == 1
    assert _measure(home, now)[0][0] <= 20
    record_skill_usage_events(_store(home), [_event("manual_get", "review", "task-next")])
    assert _measure(home, now)[1]["skills"]["copied"] == 1
    with usage.usage_connection(root) as db:
        assert db.execute("SELECT task_id FROM usage_skill_events WHERE sequence=1").fetchone()[0] == "task-next"
    assert _measure(home, now)[0][0] <= 20
    (root / "tasks/2024-01-01").mkdir(parents=True)
    repo = _repository(home)
    task = _round(repo, home, _job(repo), now - 100, [("pwd", 0)])
    assert usage.refresh_owner_usage_if_due(home, interval_seconds=1, now=now)["partial"]
    assert _account(root, task)[:2] == ("pending", 1)
    assert usage.refresh_owner_usage_if_due(home, interval_seconds=1, now=now + 899)["partial"]
    assert usage.refresh_owner_usage_if_due(home, interval_seconds=1, now=now + 900)["rounds"] == 1
    assert _account(root, task)[:2] == ("complete", 1)
    assert usage.refresh_owner_usage_if_due(home, interval_seconds=1, now=now + 1800)["reason"] == "unchanged"


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_late_location_and_rotation_only_on_second_look(tmp_path, provider):
    home, now = _home(tmp_path, provider), time.time()
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    shared = _waiting(home, 60, now)
    task = f"srun_{100001:032x}"
    usage.run_owner_usage_maintenance(home, now=now)
    assert _account(root, task) == ("pending", 1, 1, 1)
    folder = root / "tasks/2024-01-01/旧轮次"
    owner = home.owner_id or "local/main"
    _tool_record(root, folder, task, owner, now)
    replacement = shared.with_suffix(".new")
    row = json.loads(shared.read_text().splitlines()[0])
    replacement.write_text(json.dumps(dict(row, call_id="rotated")) + "\n")
    os.replace(replacement, shared)
    home.global_index_active_tasks_jsonl.write_text(
        json.dumps(dict(task_id=task, owner_id=owner, task_path=str(folder))) + "\n")
    assert _measure(home, now + 899)[0][2] == 0
    assert _account(root, task) == ("pending", 1, 1, 1)
    assert not usage.run_owner_usage_maintenance(home, now=now + 900)["partial"]
    assert _account(root, task) == ("complete", 3, 3, 3)
    replacement.write_text(json.dumps(dict(row, call_id="after")) + "\n")
    os.replace(replacement, shared)
    assert _measure(home, now + 1800)[0][2] == 0
    assert _account(root, task) == ("complete", 3, 3, 3)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_unreadable_or_foreign_task_is_retried_after_the_deadline(tmp_path, provider):
    home, now = _home(tmp_path, provider), time.time()
    root, owner = home.owner_home_dir, home.owner_id or "local/main"
    _seed_usage(home, 5000, now)
    _waiting(home, 60, now)
    usage.run_owner_usage_maintenance(home, now=now)
    links = root / "conversations/tasks"
    links.mkdir(parents=True, exist_ok=True)
    states = {}
    for number in (100001, 100003, 100005):
        task = f"srun_{number:032x}"
        folder = root / "tasks/2024-01-01" / str(number)
        state = _tool_record(root, folder, task, "other-owner", now)
        states[task] = state
        record = json.dumps(dict(task_id=task, owner_id=owner, task_path=str(folder)))
        if number == 100001:
            home.global_index_active_tasks_jsonl.write_text(record + "\n")
        else:
            (links / (task + ".json")).write_text(record)
        if number == 100005:
            state.write_text("{broken")
    for offset in (900, 1800):
        result = usage.run_owner_usage_maintenance(home, now=now + offset)
        assert result["partial"]
        for task in states:
            assert _account(root, task) == ("pending", 1, 1, 1)
    for task, state in states.items():
        state.write_text(json.dumps(dict(task_id=task, owner_id=owner, status="DONE")))
    assert usage.run_owner_usage_maintenance(home, now=now + 1801)["rounds"] == len(states)
    for task in states:
        assert _account(root, task) == ("complete", 2, 2, 2)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_host_rounds_and_unpublished_packed_runs(tmp_path, provider):
    with patch.object(packing, "FEISHU", "ou_synthetic"):
        env = packing.env.__wrapped__(tmp_path, SimpleNamespace(param=provider))
    root, now = env.root, time.time()
    _seed_usage(env.home, 5000, now)
    packed, empty = (packing._run(env, i) for i in (50001, 50002))
    path = packed[1] / "work/blobs/tool_outputs/index.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(kind="tool_call", task_id=packed[0], call_id="packed", tool="run_command",
                                    parameters={"command": "pwd"}, created_at=now)) + "\n")
    assert packing._page(env)["packed_runs"] == 2
    assert not packed[1].exists() and not empty[1].exists()
    shared = root / "blobs/tool_outputs/index.jsonl"
    shared.parent.mkdir(parents=True, exist_ok=True)
    direct, quiet, model, repaired = [f"srun_{n:032x}" for n in range(50003, 50007)]
    shared.write_text(json.dumps(dict(kind="tool_call", task_id=direct, call_id="direct", tool="scripts",
                                      created_at=now)) + "\n")
    with usage.usage_connection(root) as db:
        for task, fields in [(direct, {"use_llm": False}), (model, {"use_llm": False, "model_call_count": 1}),
                             (quiet, {"pre_script_observation": {"status": "quiet"}, "model_call_count": 0}),
                             (repaired, {"execution_target": {"kind": "script", "asset_id": "review"},
                                         "model_call_count": 1}),
                             (packed[0], {}), (empty[0], {})]:
            facts = usage.round_facts(dict(run_id=task, job_id="watch", started_at=now - 2,
                                           ended_at=now, status="done", **fields))
            usage._insert_pending(db, facts, now=now)
    result = usage.run_owner_usage_maintenance(env.home, now=now)
    assert (result["rounds"], result["calls"]) == (4, 2)
    assert _account(root, packed[0]) == ("complete", 1, 1, 1)
    assert _account(root, empty[0])[:2] == ("no_calls", 0)
    assert _account(root, direct)[:2] == ("complete", 1)
    assert _account(root, quiet)[:2] == ("no_calls", 0)
    assert _account(root, model)[:2] == ("pending", 0)
    assert _account(root, repaired)[:2] == ("pending", 0)
    with shared.open("a") as stream:
        stream.write(json.dumps(dict(kind="tool_call", task_id=direct, call_id="after", tool="scripts",
                                     created_at=now)) + "\n")
    usage.run_owner_usage_maintenance(env.home, now=now + 900)
    assert _account(root, direct)[:2] == ("complete", 1)
    assert _account(root, repaired)[:2] == ("target", 0)
