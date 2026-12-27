"""本地与飞书共用使用账。计数覆盖整拍维护和实际 SQLite 语句。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests import test_fr_monitor_run_pack as packing
from agent_py_agent.tests.test_asset_usage_store import BASE, _job, _repository, _round
from agent_py_agent.tests.test_hist_fix1 import _tool_record
from agent_py_agent.tests.test_hist_fix1b import _account
from agent_py_agent.tests.test_hist_usage import _seed_usage
from agent_py_agent.tests.test_s4_5g_idle_floor import _fs_calls


def _home(root, provider):
    base = ensure_my_agent_home(root)
    if provider == "local":
        return base
    owner = OwnerIdentity.provider_user("feishu", "ou_synthetic")
    return home_paths_with_owner(base, ensure_owner_home(base.root, owner))


def _waiting(home, size, now):
    root = home.owner_home_dir
    (root / "tasks/2024-01-01").mkdir(parents=True)
    shared = root / "blobs/tool_outputs/index.jsonl"
    shared.parent.mkdir(parents=True, exist_ok=True)
    with usage.usage_connection(root) as db, shared.open("w", encoding="utf-8") as stream:
        for i in range(size):
            task = f"srun_{100000 + i:032x}"
            facts = usage.round_facts(dict(run_id=task, job_id="watch", status="done",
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

    with (patch.object(sqlite3, "connect", traced), _fs_calls() as files,
          patch.object(os, "pread", wraps=os.pread) as reads,
          patch.object(usage, "collect_round_calls", wraps=usage.collect_round_calls) as collect):
        result = usage.run_owner_usage_maintenance(home, now=now)
    assert sql
    checks = [query for query in sql if "AS unchanged" in query]
    assert len(checks) == 1
    with usage.usage_connection(home.owner_home_dir) as db:
        plans = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + checks[0])]
    assert not any(plan.startswith(("SCAN c", "SCAN r")) for plan in plans), plans
    return (sum(files.values()) + reads.call_count, len(sql), collect.call_count), result


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_waiting_rounds_need_no_individual_work(tmp_path, provider, capsys):
    now = time.time()
    costs, outcomes = [], []
    for size in (60, 600):
        home = _home(tmp_path / str(size), provider)
        root = home.owner_home_dir
        _seed_usage(home, size // 60 * 5000, now)
        _waiting(home, size, now)
        first = usage.run_owner_usage_maintenance(home, now=now)
        assert first["partial"] and not first["rounds"]
        early, waiting = _measure(home, now + 899)
        due, settled = _measure(home, now + 900)
        idle, finished = _measure(home, now + 1800)
        costs.append((early, due, idle))
        with usage.usage_connection(root) as db:
            rows = db.execute("SELECT coverage,count(*) FROM usage_rounds WHERE job_id='watch' "
                              "GROUP BY coverage").fetchall()
        outcomes.append((waiting["partial"], settled["rounds"], settled["calls"], settled["partial"],
                         finished["rounds"], dict(rows)))
    with capsys.disabled():
        print(provider, "60/600 轮，文件、SQL、抽取次数", costs, outcomes)
    assert costs[0] == costs[1]
    assert all(collect == 0 for _, _, collect in costs[0])
    assert outcomes == [(True, size, size // 2, False, 0, {"complete": size // 2, "no_calls": size // 2})
                        for size in (60, 600)]


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_late_location_after_settlement_and_shared_rotation(tmp_path, provider):
    now = time.time()
    home = _home(tmp_path, provider)
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    shared = _waiting(home, 60, now)
    task = f"srun_{100001:032x}"
    usage.run_owner_usage_maintenance(home, now=now)
    usage.run_owner_usage_maintenance(home, now=now + 900)
    assert _account(root, task) == ("complete", 1, 1, 1)
    folder = root / "tasks/2024-01-01/旧轮次"
    owner = home.owner_id or "local/main"
    _tool_record(root, folder, task, owner, now)
    replacement = shared.with_suffix(".new")
    row = json.loads(shared.read_text().splitlines()[0])
    replacement.write_text(json.dumps(dict(row, call_id="rotated")) + "\n")
    os.replace(replacement, shared)
    home.global_index_active_tasks_jsonl.write_text(
        json.dumps(dict(task_id=task, owner_id=owner, task_path=str(folder))) + "\n")
    usage.run_owner_usage_maintenance(home, now=now + 901)
    assert _account(root, task) == ("complete", 3, 3, 3)
    usage.run_owner_usage_maintenance(home, now=now + 1801)
    assert _account(root, task) == ("complete", 3, 3, 3)
    # 定位补齐后，共享文件还可能再轮转一次，不能用新文件覆盖前两次已归属的调用。
    replacement.write_text(json.dumps(dict(row, call_id="another")) + "\n")
    os.replace(replacement, shared)
    usage.run_owner_usage_maintenance(home, now=now + 2701)
    assert _account(root, task) == ("complete", 4, 4, 4)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_only_changed_shared_round_is_extracted(tmp_path, provider):
    now = time.time()
    home = _home(tmp_path, provider)
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    shared = _waiting(home, 60, now)
    task = f"srun_{100001:032x}"
    usage.run_owner_usage_maintenance(home, now=now)
    row = json.loads(shared.read_text().splitlines()[0])
    with shared.open("a") as stream:
        stream.write(json.dumps(dict(row, task_id=f"srun_{200001:032x}", parameters={"command": task})) + "\n")
    assert _measure(home, now + 900)[0][2] == 0
    assert _account(root, task) == ("complete", 1, 1, 1)
    with shared.open("a") as stream:
        stream.write(json.dumps(dict(row, call_id="late")) + "\n")
    with patch.object(usage, "collect_round_calls", wraps=usage.collect_round_calls) as collect:
        usage.run_owner_usage_maintenance(home, now=now + 1800)
    assert [[item["run_id"] for item in call.args[1]] for call in collect.call_args_list] == [[task]]
    assert _account(root, task) == ("complete", 2, 2, 2)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_first_shared_file_contains_both_fresh_and_late_calls(tmp_path, provider):
    now = time.time()
    home = _home(tmp_path, provider)
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    shared = _waiting(home, 60, now)
    row = json.loads(shared.read_text().splitlines()[0])
    old, fresh = row["task_id"], f"srun_{100060:032x}"
    shared.unlink()
    assert usage.run_owner_usage_maintenance(home, now=now)["partial"]
    with usage.usage_connection(root) as db:
        usage._insert_pending(db, usage.round_facts(dict(run_id=fresh, status="done", use_llm=False,
                                                       started_at=now, ended_at=now + 1)), now=now + 1)
    shared.write_text(json.dumps(row) + "\n" + json.dumps(dict(row, task_id=fresh)) + "\n")
    usage.run_owner_usage_maintenance(home, now=now + 900)
    assert _account(root, fresh)[:2] == ("complete", 1)
    assert _account(root, old)[:2] == ("pending", 1)
    assert not usage.run_owner_usage_maintenance(home, now=now + 1800)["partial"]
    assert _account(root, old) == ("complete", 1, 1, 1)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_publications_for_new_tasks_do_not_keep_old_rounds_pending(tmp_path, provider):
    now = time.time()
    home = _home(tmp_path, provider)
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    _waiting(home, 60, now)
    assert usage.run_owner_usage_maintenance(home, now=now)["partial"]
    with home.global_index_active_tasks_jsonl.open("w") as source:
        source.write(json.dumps(dict(task_id="other", owner_id=home.owner_id or "local/main",
                                     task_path="tasks/other")) + "\n")
    result = usage.run_owner_usage_maintenance(home, now=now + 900)
    assert (result["partial"], result["rounds"], result["calls"]) == (False, 60, 30)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_refresh_sees_late_publication_without_more_history(tmp_path, provider):
    home = _home(tmp_path, provider)
    repo = _repository(home)
    task = _round(repo, home, _job(repo), BASE, [("pwd", 0)])
    now, root = BASE + 600, home.owner_home_dir
    _seed_usage(home, 5000, now)
    folder = root / "tasks/2024-01-01/旧轮次"
    owner = home.owner_id or "local/main"
    _tool_record(root, folder, task, owner, now)

    def refresh(turn):
        return usage.refresh_owner_usage_if_due(home, interval_seconds=900, now=now + 900 * turn)

    assert refresh(0)["partial"]
    assert not refresh(1)["partial"]
    assert refresh(2)["reason"] == "unchanged"
    assert _account(root, task) == ("complete", 1, 1, 1)
    with home.global_index_active_tasks_jsonl.open("w") as source:
        for i in range(512):
            source.write(json.dumps(dict(task_id=f"old-{i}", owner_id=owner, task_path="tasks/old/x")) + "\n")
        source.write(json.dumps(dict(task_id=task, owner_id=owner, task_path=str(folder))) + "\n")
    with patch.object(usage, "collect_round_calls", wraps=usage.collect_round_calls) as collect:
        results = [refresh(turn) for turn in range(3, 10)]
    assert results[-1]["reason"] == "unchanged"
    assert _account(root, task) == ("complete", 2, 2, 2)
    assert collect.call_count <= 2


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
    direct, quiet, model = [f"srun_{n:032x}" for n in range(50003, 50006)]
    shared.write_text(json.dumps(dict(kind="tool_call", task_id=direct, call_id="direct", tool="scripts",
                                      created_at=now)) + "\n")
    with usage.usage_connection(root) as db:
        for task, fields in [(direct, {"use_llm": False}), (model, {"use_llm": False, "model_call_count": 1}),
                             (quiet, {"pre_script_observation": {"status": "quiet"}, "model_call_count": 0}),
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
    with shared.open("a") as stream:
        stream.write(json.dumps(dict(kind="tool_call", task_id=direct, call_id="after", tool="scripts",
                                     created_at=now)) + "\n")
    usage.run_owner_usage_maintenance(env.home, now=now + 900)
    assert _account(root, direct)[:2] == ("complete", 2)


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_old_partial_page_new_round_first_and_skill_mirror(tmp_path, provider):
    home, now = _home(tmp_path, provider), time.time()
    root = home.owner_home_dir
    _seed_usage(home, 5000, now)
    shared = _waiting(home, 60, now)
    old = f"srun_{100001:032x}"
    fresh = f"srun_{100060:032x}"
    with usage.usage_connection(root) as db:
        # 上一版的部分入账行没有来源代次，只有调用身份和已经落账的明细。
        facts = usage.round_facts(dict(run_id=old, job_id="watch", status="done", started_at=now - 3,
                                       ended_at=now - 2))
        _, call = usage._call_from_index_row(json.loads(shared.read_text().splitlines()[0]), {old})
        record = usage.build_round_rows(facts, [call], usage._PassScripts(root), now=now, coverage="pending")
        usage.write_round_rows(db, [record])
        usage._save_state(db, "lookup_retry:" + old,
                          {"reason": "incomplete_sources", "observations": usage._observations([call])})
        db.execute("DROP TABLE usage_source_checks")
        usage._insert_pending(db, usage.round_facts(dict(run_id=fresh, status="done", job_id="watch",
                                                       use_llm=False, started_at=now - 1, ended_at=now)), now=now)
    shared.write_text("")
    with patch.object(usage, "collect_round_calls", wraps=usage.collect_round_calls) as collect:
        usage.run_owner_usage_maintenance(home, now=now, max_rounds=12)
    assert collect.call_args_list[0].args[1][0]["run_id"] == fresh
    assert all(len(call.args[1]) <= 12 for call in collect.call_args_list)
    assert _account(root, fresh)[:2] == ("no_calls", 0)
    assert _account(root, old) == ("pending", 1, 1, 1)
    with usage.usage_connection(root) as db:
        db.executemany("INSERT INTO usage_skill_events(at,skill_id,event,task_id,task_key,version) "
                       "VALUES(?, 'review', ?, ?, ?, '')",
                       [(now, event, old, old) for event in ("host_injected", "executed", "manual_get")])
    assert not usage.run_owner_usage_maintenance(home, now=now + 900)["partial"]
    assert _account(root, old) == ("complete", 1, 1, 1)
    with usage.usage_connection(root) as db:
        assert dict(db.execute("SELECT source,count FROM run_asset_usage WHERE run_id=? AND kind='skill'", (old,))) == {
            "active": 2, "carried": 1}
        assert db.execute("SELECT outcome FROM usage_skill_outcomes WHERE task_key=?", (old,)).fetchone()[0] == "helped"
        # 同秒还有 2500 轮，第一片清完早先的待办，第二片才轮到同秒末尾的新轮次。
        usage.prune_usage(db, now=now + 32 * 86400)
        assert [row[0] for row in db.execute("SELECT run_id FROM usage_source_checks")] == [fresh]
        usage.prune_usage(db, now=now + 32 * 86400)
        assert not db.execute("SELECT 1 FROM usage_source_checks").fetchone()
