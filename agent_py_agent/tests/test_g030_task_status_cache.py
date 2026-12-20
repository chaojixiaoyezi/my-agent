"""目录缓存只保留仍需观察的状态；旧格式文件复开不等历史复核计时器。"""

import json
import os
import time

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery

HISTORICAL_TASKS = 20_000
ACTIVE_TASKS = 20
# 一个 owner、一种账本及一个关联目录；没有其它任务会使用这个路径前缀。
CACHE_SLACK = 0


def _write(path, task_id, status, *, replace=False):
    target = path.with_suffix(".pending") if replace else path
    target.write_text(json.dumps({"task_id": task_id, "status": status}), encoding="utf-8")
    if replace:
        target.replace(path)


def _key(index):
    return f"task-{index:05d}"


def _roots(home):
    return home / "runs/2026-12-20", home / "workspace/runtime/workspaces/one/conversations/tasks"


def _state(day, index):
    return day / f"run-{index:05d}" / "work/state.json"


def _seed(home, historical, active):
    day, links = _roots(home)
    day.mkdir(parents=True)
    links.mkdir(parents=True)
    old = time.time_ns() - 300_000_000_000
    for index in range(historical + active):
        task_id = _key(index)
        state, link = _state(day, index), links / f"{task_id}.json"
        state.parent.mkdir(parents=True)
        settled = index < historical
        _write(state, task_id, "DONE" if settled else "RUNNING")
        _write(link, task_id, "completed" if settled else "active")
        if settled:
            os.utime(state, ns=(old, old))
            os.utime(link, ns=(old, old))


def _task_entries(home):
    prefix = str(home) + os.sep
    return sum(key.startswith(prefix) for key in discovery._TASK_STATUS_CACHE)


def _directory_sizes(home):
    day, links = _roots(home)
    ledger = discovery._LEDGER_DATE_DIR_CACHE[str(day)]
    link = discovery._FACT_DIRECTORY_CACHE[f"{links}:link:*.json"]
    return tuple((len(p.records), len(p.statuses), len(p.run_names)) for p in (ledger, link))


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    home = tmp_path_factory.mktemp("g030")
    _seed(home, HISTORICAL_TASKS, ACTIVE_TASKS)
    found = discovery.unfinished_task_ids(home)
    return home, found, _task_entries(home), _directory_sizes(home)


def test_same_wake_candidates_as_the_old_scan(history):
    _home, found, _entries, _sizes = history
    expected = [_key(i) for i in reversed(range(HISTORICAL_TASKS, HISTORICAL_TASKS + ACTIVE_TASKS))]
    assert found == expected


def test_verified_terminal_history_is_not_resident(history):
    _home, _found, entries, sizes = history
    assert entries <= ACTIVE_TASKS + CACHE_SLACK, (entries, sizes)
    assert all(max(rows) <= ACTIVE_TASKS for rows in sizes), sizes


def test_atomic_link_reopens_an_old_ledger_next_scan(history):
    home, found, _entries, _sizes = history
    day, links = _roots(home)
    task_id = _key(0)
    old_day = day.stat().st_mtime_ns
    _write(_state(day, 0), task_id, "RUNNING", replace=True)
    _write(links / f"{task_id}.json", task_id, "active", replace=True)
    assert day.stat().st_mtime_ns == old_day
    assert discovery.unfinished_task_ids(home) == sorted([*found, task_id], reverse=True)


def test_live_link_follows_its_ledger_in_place_without_directory_change(tmp_path):
    _seed(tmp_path, 40, 1)
    day, links = _roots(tmp_path)
    task_id = _key(0)
    _write(links / f"{task_id}.json", task_id, "active", replace=True)
    assert discovery.unfinished_task_ids(tmp_path) == [_key(40)]
    before = day.stat().st_mtime_ns
    _write(_state(day, 0), task_id, "RUNNING")
    assert day.stat().st_mtime_ns == before
    assert discovery.unfinished_task_ids(tmp_path) == [_key(40), task_id]


def test_live_status_reuses_fingerprint_and_settlement_drops_it(tmp_path):
    path = tmp_path / "state.json"
    _write(path, "one", "RUNNING")
    assert discovery._read_cached_task_status_fields(path) == ("one", "RUNNING")
    hits = discovery._TASK_STATUS_CACHE.stats()["hits"]
    assert discovery._read_cached_task_status_fields(path) == ("one", "RUNNING")
    assert discovery._TASK_STATUS_CACHE.stats()["hits"] == hits + 1
    _write(path, "one", "DONE")
    assert discovery._read_cached_task_status_fields(path) == ("one", "DONE")
    assert str(path) not in discovery._TASK_STATUS_CACHE


def test_last_closed_link_releases_previous_ledger_snapshot(tmp_path):
    _seed(tmp_path, 40, 1)
    day, links = _roots(tmp_path)
    task_id = _key(40)
    assert discovery.unfinished_task_ids(tmp_path) == [task_id]
    _write(_state(day, 40), task_id, "DONE", replace=True)
    _write(links / f"{task_id}.json", task_id, "completed", replace=True)
    assert discovery.unfinished_task_ids(tmp_path) == []
    ledger = discovery._LEDGER_DATE_DIR_CACHE.get(str(day))
    assert _task_entries(tmp_path) == 0
    assert ledger is None or not ledger.records


def test_incomplete_canonical_link_keeps_the_original_closeout_precheck(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repo = RuntimeRepository(tmp_path / "runtime.db")
    task = "truncated-link"
    run = repo.record_run_creation(owner_id="local/main", goal="g", conversation_task_id=task, run_id=task,
                                   role="main")
    repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done", attempt_id=run["attempt_id"])
    folder = _roots(tmp_path)[1]
    folder.mkdir(parents=True)
    (folder / f"{task}.json").write_text("{", encoding="utf-8")
    scan = discovery._directory_scan(folder, "link")
    checked = []
    preview = repo.preview_task_run_agent_tree

    def record(**kwargs):
        checked.append(kwargs["task_run_id"])
        return preview(**kwargs)

    monkeypatch.setattr(repo, "preview_task_run_agent_tree", record)
    discovery._reconcile_terminal_conversation_task_runs(repo, {}, (folder,), link_scans=(scan,))
    assert checked == []
