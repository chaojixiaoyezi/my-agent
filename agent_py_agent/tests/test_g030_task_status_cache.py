"""目录缓存只保留仍需观察的状态；旧格式文件复开不等历史复核计时器。"""

import json
import os
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery

HISTORICAL_TASKS = 20_000
ACTIVE_TASKS = 20
# 一个 owner、一种账本及一个关联目录；没有其它任务会使用这个路径前缀。
CACHE_SLACK = 0


def _write(path, task_id, status, *, replace=False, **details):
    target = path.with_suffix(".pending") if replace else path
    target.write_text(json.dumps({"task_id": task_id, "status": status, **details}), encoding="utf-8")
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


def _watch_ledger_enumerations(home, monkeypatch):
    """记录实际 scandir 的账本目录；不替换枚举结果。"""
    real = os.scandir
    ledger_roots = (home / "runs", home / "tasks")
    scanned = []

    def scandir(path):
        if isinstance(path, (str, Path)):
            path = Path(path)
            if any(path.is_relative_to(root) for root in ledger_roots):
                scanned.append(path)
        return real(path)

    monkeypatch.setattr(discovery.os, "scandir", scandir)
    return scanned


@pytest.mark.parametrize("reopen", [False, True], ids=["new", "reopen"])
def test_located_link_only_reads_its_own_ledger(tmp_path, monkeypatch, reopen):
    _seed(tmp_path, 40, 1)
    day, links = _roots(tmp_path)
    other = tmp_path / "tasks" / "2026-12-19"
    _state(other, 0).parent.mkdir(parents=True)
    _write(_state(other, 0), "ordinary-history", "DONE")
    baseline = _key(40)
    _write(links / f"{baseline}.json", baseline, "active", task_path=str(_state(day, 40).parent.parent))
    assert discovery.unfinished_task_ids(tmp_path) == [baseline]
    scanned = _watch_ledger_enumerations(tmp_path, monkeypatch)
    index = 0 if reopen else 41
    state = _state(day, index)
    if not reopen:
        state.parent.mkdir(parents=True)
    key = _key(index)
    _write(state, key, "RUNNING", replace=reopen)
    # 同一生产格式支持本户绝对路径及相对于本户的落盘位置。
    workspace = state.parent.parent
    _write(links / f"{key}.json", key, "active", replace=reopen,
           task_path=str(workspace.relative_to(tmp_path) if reopen else workspace))
    expected = sorted([baseline, key], reverse=True)
    assert discovery.unfinished_task_ids(tmp_path) == expected
    assert scanned == []


@pytest.mark.parametrize("known_day", [True, False], ids=["date-matches", "date-uncertain"])
def test_legacy_link_uses_its_date_when_confirmed(tmp_path, monkeypatch, known_day):
    _seed(tmp_path, 40, 0)
    day, links = _roots(tmp_path)
    first = tmp_path / "tasks" / "2026-12-19" / "old-run" / "work/state.json"
    first.parent.mkdir(parents=True)
    _write(first, "older", "DONE")
    key = _key(0)
    _write(_state(day, 0), key, "RUNNING", replace=True)
    published = datetime(2026, 12, 20 if known_day else 18, 12, tzinfo=timezone.utc).timestamp()
    _write(links / f"{key}.json", key, "active", replace=True, created_at=published)
    scanned = _watch_ledger_enumerations(tmp_path, monkeypatch)
    assert discovery.unfinished_task_ids(tmp_path) == [key]
    assert day in scanned
    if known_day:
        assert scanned == [day]
    else:
        # The date hint missed; the historical date listing was resumed, but stops once it proves this task.
        assert tmp_path / "runs" in scanned


def test_waiting_scheduler_observes_settlement_and_drops_its_link_cache(tmp_path):
    scheduler = tmp_path / "data/scheduler/store.json"
    scheduler.parent.mkdir(parents=True)
    now = time.time()
    run_id = "waiting-monitor-run"
    scheduler.write_text(json.dumps({"jobs": {}, "runs": {
        run_id: {"run_id": run_id, "status": "waiting", "updated_at": now - 1},
    }}), encoding="utf-8")
    link = tmp_path / "conversations/tasks" / f"{run_id}.json"
    link.parent.mkdir(parents=True)
    _write(link, run_id, "active")
    deadline = []
    assert discovery._has_due_scheduler_fact(tmp_path, deadline_out=deadline) is False
    assert deadline and deadline[0] >= now + 60
    assert str(link) in discovery._TASK_STATUS_CACHE

    _write(link, run_id, "completed", replace=True)
    assert discovery._has_due_scheduler_fact(tmp_path) is True
    assert str(link) not in discovery._TASK_STATUS_CACHE


def test_date_projection_real_capacity_evicts_owner_membership(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "_LEDGER_DATE_DIR_CACHE", OrderedDict())
    monkeypatch.setattr(discovery, "_LEDGER_DATES_BY_OWNER", {})
    first = tmp_path / "runs"
    start = date(2000, 1, 1)
    old = first / start.isoformat()
    state = _state(old, 0)
    state.parent.mkdir(parents=True)
    _write(state, "old-live", "RUNNING")
    discovery._directory_scan(old, "ledger")
    assert str(state) in discovery._TASK_STATUS_CACHE
    assert discovery._DIRECTORY_CACHE_MAX_ENTRIES == 4096
    for offset in range(1, 4097):
        day = first / (start + timedelta(days=offset)).isoformat()
        day.mkdir()
        discovery._directory_scan(day, "ledger")
    assert len(discovery._LEDGER_DATE_DIR_CACHE) == 4096
    assert {tmp_path: set(discovery._LEDGER_DATE_DIR_CACHE)} == discovery._LEDGER_DATES_BY_OWNER
    assert str(old) not in discovery._LEDGER_DATE_DIR_CACHE
    assert str(state) not in discovery._TASK_STATUS_CACHE
    assert state.is_file()
    discovery._forget_idle_ledger(tmp_path)
    assert not discovery._LEDGER_DATES_BY_OWNER
    assert not discovery._LEDGER_DATE_DIR_CACHE


def test_modern_new_link_does_not_rescan_a_previously_located_legacy_day(tmp_path, monkeypatch):
    _seed(tmp_path, 40, 1)
    day, links = _roots(tmp_path)
    baseline = _key(40)
    assert discovery.unfinished_task_ids(tmp_path) == [baseline]
    scanned = _watch_ledger_enumerations(tmp_path, monkeypatch)
    state = _state(day, 41)
    state.parent.mkdir(parents=True)
    started = _key(41)
    _write(state, started, "RUNNING")
    _write(links / f"{started}.json", started, "active", task_path=str(state.parent.parent))
    assert discovery.unfinished_task_ids(tmp_path) == [started, baseline]
    assert scanned == []


def test_two_located_links_in_one_owner_keep_the_live_candidate(tmp_path, monkeypatch):
    day, links = _roots(tmp_path)
    task_id = "transferred"
    ready, pending = day / "published", day / "in-flight"
    for workspace in (ready, pending):
        (workspace / "work").mkdir(parents=True)
    _write(ready / "work/state.json", task_id, "RUNNING")
    workspaces = links.parents[2]
    for name, workspace in (("one", ready), ("two", pending)):
        folder = workspaces / name / "conversations/tasks"
        folder.mkdir(parents=True)
        _write(folder / f"{task_id}.json", task_id, "active", task_path=str(workspace))
    scanned = _watch_ledger_enumerations(tmp_path, monkeypatch)
    assert discovery.unfinished_task_ids(tmp_path) == [task_id]
    assert scanned == []


def _dated_link_pair(home, task_id):
    day, links = _roots(home)
    original = _state(home / "runs/2026-12-19", 0)
    current = _state(day, 0)
    for state in (original, current):
        state.parent.mkdir(parents=True)
    links.mkdir(parents=True)
    _write(links / f"{task_id}.json", task_id, "active", task_path=str(original.parent.parent))
    _write(current, task_id, "RUNNING")
    return original


def test_missing_located_ledger_recovers_same_owner_task_in_another_date(tmp_path):
    task_id = "moved"
    original = _dated_link_pair(tmp_path, task_id)
    assert not original.exists()
    assert discovery.unfinished_task_ids(tmp_path) == [task_id]


@pytest.mark.parametrize("status", ["DONE", "PAUSED"])
def test_present_nonactive_location_does_not_search_old_runs(tmp_path, monkeypatch, status):
    task_id = "settled-pointer"
    original = _dated_link_pair(tmp_path, task_id)
    _write(original, task_id, status)
    scanned = _watch_ledger_enumerations(tmp_path, monkeypatch)
    assert discovery.unfinished_task_ids(tmp_path) == []
    assert scanned == []


def test_malformed_located_ledger_is_not_missing(tmp_path):
    task_id = "incomplete-pointer"
    original = _dated_link_pair(tmp_path, task_id)
    original.write_text("{", encoding="utf-8")
    assert discovery.unfinished_task_ids(tmp_path) == []


def test_terminal_location_for_duplicate_link_blocks_missing_location_recovery(tmp_path):
    task_id = "settled-at-another-location"
    original = _dated_link_pair(tmp_path, task_id)
    _day, links = _roots(tmp_path)
    finished = original.parents[2] / "finished" / "work/state.json"
    finished.parent.mkdir(parents=True)
    _write(finished, task_id, "DONE")
    alternative = links.parents[2] / "two/conversations/tasks"
    alternative.mkdir(parents=True)
    _write(alternative / f"{task_id}.json", task_id, "active", task_path=str(finished.parent.parent))
    assert discovery.unfinished_task_ids(tmp_path) == []


def test_oversized_packed_state_is_not_a_missing_leaf(tmp_path, monkeypatch):
    from agent_py_agent.agent import user_space
    from agent_py_agent.agent.conversation.task_locator import _read_candidate
    from agent_py_agent.agent.user_space.home_indexes import task_ref_lookup_scope

    task_id = "archived-oversize"
    original = _dated_link_pair(tmp_path, task_id)
    scope = task_ref_lookup_scope(tmp_path)
    workspace = original.parent.parent
    assert _read_candidate(scope, workspace, task_id)[2] == "missing_state"
    monkeypatch.setattr(user_space, "read_packed_run_file", lambda _: b" " * (1048576 + 1))
    assert _read_candidate(scope, workspace, task_id)[2] == "unreadable_state"
    assert discovery.unfinished_task_ids(tmp_path) == []
