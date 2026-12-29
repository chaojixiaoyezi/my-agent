"""入库线程采用真实的个人库、维护游标和删除入口。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_fr_compact_legacy_pointers import _owner


def _thread(home, index, extra=()):
    name = f"thread_{index:06}"
    refs = [f"R-{index:06}-{i}" for i in range(8)] + [f"assets/ref-{index}.bin", "共同", "内\0部", *extra]
    thread = ConversationThread(name, "probe", owner_id=home.owner_id, updated_at=datetime.now(timezone.utc).timestamp(),
                                metadata={"source_refs": refs})
    path = home.owner_home_dir / "conversations/threads" / f"{name}.json"
    kept_files.write(path, json.dumps(thread.to_dict()).encode(), durable=False)
    return path


@pytest.fixture(params=["local", "feishu"])
def home(tmp_path, request):
    result = _owner(tmp_path / "home", request.param, new=True)
    try:
        yield result
    finally:
        scan.release_owner_pin_builds(result.owner_home_dir)


def _fill(home, count):
    for first in range(0, count, 500):
        with kept_files.transaction(home.owner_home_dir, scope="user", durable=False):
            for i in range(first, first + 500):
                _thread(home, i)


def test_maintenance_never_renews_the_callers_deadline(home, monkeypatch):
    _fill(home, 1000)
    instant = 0.0
    clock = SimpleNamespace(monotonic=lambda: instant)
    monkeypatch.setattr(budgets, "time", clock)
    monkeypatch.setattr(scan, "time", clock)
    previous = scan._PinProjection.current
    deadlines = []

    def advance(snapshot, errors, *, target=None):
        nonlocal instant
        deadlines.append(snapshot.budget.deadline)
        result = previous(snapshot, errors, target=target)
        instant = snapshot.budget.deadline
        return result

    monkeypatch.setattr(scan._PinProjection, "current", advance)
    with scan._PIN_MAINTENANCE_STOP.set(Event()):
        report = scan.build_retention_plan(home=home, candidates=CandidateService(home.owner_memory_candidates_jsonl),
                                           scan_cursor={}, scan_budget=budgets.RetentionScanBudget.default())
    assert report.scan_partial and not report.errors
    assert deadlines == [budgets.RETENTION_SCAN_SLICE_MS / 1000]


def _advance(home):
    errors = []
    now = datetime.now(timezone.utc)
    result = scan.current_retention_pins(home, (), errors, now=now, scan_budget=budgets.RetentionScanBudget.default())
    assert not errors
    return result


def _finish(home):
    for _ in range(4000):
        pins, complete = _advance(home)
        if complete:
            return pins
        assert not pins.complete
    pytest.fail("未在切片预算内完成引用核验")


@pytest.mark.parametrize("count", [1000, 10000])
def test_verified_directory_does_not_retain_or_sweep_individual_threads(home, count, monkeypatch):
    _fill(home, count)
    root = home.owner_home_dir
    threads = root / "conversations/threads"
    stamp = scan._PinProjection._stamp
    calls = 0

    def count_leaf(snapshot, path):
        nonlocal calls
        calls += path.parent == threads
        return stamp(snapshot, path)

    monkeypatch.setattr(scan._PinProjection, "_stamp", count_leaf)
    pins = _finish(home)
    snapshot = scan._CURRENT_PIN_BUILDS[root]
    print(count, calls, len(snapshot.sources), len(snapshot.units))
    assert {"共同", "内\0部", "R-000000-0", f"R-{count-1:06}-7"} <= pins.ids
    assert pins.ids.isdisjoint({"内", "部", "R-000000-", "R-000000-09"})
    assert len(pins.ids) == len(set(pins.ids))
    assert pins.paths.overlaps(root / "assets")
    assert pins.paths.overlaps(threads / "assets/ref-1.bin/child")
    assert not pins.paths.overlaps(root / "assets/ref-1.bin-sibling")
    assert calls == 0
    assert not any(path.parent == threads for path in snapshot.sources)
    assert not any(u.kind == "thread" for u in snapshot.units.values())
    assert _finish(home) is pins
    _thread(home, 0, ["published-edit"])
    assert "published-edit" in _finish(home).ids and "published-edit" not in pins.ids


def test_publication_leaves_the_first_conversation_page_for_the_following_slice(home, monkeypatch):
    _fill(home, 1000)
    stamps = []
    read_page = scan._budgeted_discovery_actions

    def discover(context):
        stamps.append(len(context.scan_cursor))
        return read_page(context)

    monkeypatch.setattr(scan, "_budgeted_discovery_actions", discover)
    service = CandidateService(home.owner_memory_candidates_jsonl)
    cursor = {}
    for _ in range(512):
        report = scan.build_retention_plan(home=home, candidates=service, scan_cursor=cursor,
                                           scan_budget=budgets.RetentionScanBudget.default())
        assert not report.errors
        cursor = report.scan_cursor
        resident = scan._CURRENT_PIN_BUILDS.get(home.owner_home_dir)
        if resident and resident.value:
            break
    assert resident and resident.value and resident.value[1]
    assert report.scan_partial and not stamps
    for _ in range(32):
        report = scan.build_retention_plan(home=home, candidates=service, scan_cursor=cursor,
                                           scan_budget=budgets.RetentionScanBudget.default())
        assert not report.errors
        cursor = report.scan_cursor
        if not report.scan_partial:
            break
    assert stamps and not report.scan_partial


def _targets(home):
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    from agent_py_agent.tests.test_issues_w8_subagent_retention import _projection
    from agent_py_agent.tests.test_issues_w9_asset_auxiliary import automatic
    from agent_py_agent.tests.test_issues_w9_tool_output_retention import artifact

    root = home.owner_home_dir
    now = datetime.now(timezone.utc)
    repo = RuntimeRepository(runtime_db_path(root))
    output, _ = artifact((home, repo, now), name="expired-call")
    protected, _ = artifact((home, repo, now), name="kept-call")
    proposal = automatic((home, now))
    archive = _projection(home, root, now.timestamp(), run_id="retired-child", days=31, runtime=False)
    created = repo.record_run_creation(owner_id=home.owner_id, goal="test", run_id="retired-child")
    repo.settle_agent_run(agent_run_id=created["agent_run_id"], status="done", attempt_id=created["attempt_id"])
    conversation = ConversationStore(root / "conversations")
    store = conversation.session_tasks
    target = conversation.threads.create(owner_id=home.owner_id, title="接收方").thread_id
    old = now.timestamp() - 32 * 86400
    task = store.create(SessionTaskDraft("", target, "正文" * 1500, body_dedupe_key="sample-body"), now=old)
    store.advance(task.task_id, SessionTaskUpdate("accepted"), now=old)
    task = store.advance(task.task_id, SessionTaskUpdate("done", summary="已完成" * 1500), now=old + 10)
    return now, output, protected, proposal, archive, store, task.task_id


def _delete(home, targets):
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        resolve_storage_lane,
        validate_lane_receipt,
    )

    now, output, protected, proposal, archive, store, task_id = targets
    counts = {}
    for kind in ("tool_outputs", "asset_auxiliary", "session_task_payloads", "subagents"):
        cursor = {}
        for _ in range(128):
            request = StorageLaneRequest(kind, home, now.timestamp(), cursor, StorageLaneBudget(None, None, None),
                                         False, False, None, None)
            row = validate_lane_receipt(resolve_storage_lane(kind)(request))
            assert not row.get("errors"), row
            if row["deleted_items"]:
                counts[kind] = row["deleted_items"]
                break
            cursor = {} if row["complete"] else row["cursor"]
        assert kind in counts, row
    assert protected.is_file() and not output.exists()
    assert not proposal.exists() and not archive.exists()
    assert store.require(task_id).metadata["payload_retired"]
    return counts


def test_new_reference_in_an_already_scanned_page_survives_all_four_lanes(home, monkeypatch):
    _fill(home, 1000)
    targets = _targets(home)
    seen = set()
    read = kept_files.read_with_stat

    def observe(path, **kwargs):
        if path.parent.name == "threads":
            seen.add(path.name)
        return read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", observe)
    for _ in range(500):
        assert not _advance(home)[1]
        if len(seen) > 128:
            break
    assert "thread_000000.json" in seen
    _thread(home, 0, [str(targets[2])])
    pins = _finish(home)
    assert pins.protects(targets[2], [])
    assert len(scan._CURRENT_PIN_BUILDS[home.owner_home_dir].sources) < 128
    print(_delete(home, targets))


def _persist(home):
    service = CandidateService(home.owner_memory_candidates_jsonl)
    with budgets.cursor_pass(home):
        report = scan.build_retention_plan(home=home, candidates=service, scan_cursor=budgets.load_scan_cursor(home),
                                           scan_budget=budgets.RetentionScanBudget.default())
        assert not report.errors
        budgets.save_scan_cursor(home, report.scan_cursor)
    return report


@pytest.mark.parametrize("count", [1000, 10000])
def test_restart_does_not_parse_the_proven_prefix_again(home, count, monkeypatch):
    _fill(home, count)
    threads = home.owner_home_dir / "conversations/threads"
    seen = []
    read = kept_files.read_with_stat

    def observe(path, **kwargs):
        if path.parent == threads:
            seen.append(path.name)
        return read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", observe)
    for _ in range(count):
        assert _persist(home).scan_partial
        if len(seen) >= count // 2:
            break
    first = len(seen)
    assert count // 2 <= first < count
    scan.release_owner_pin_builds(home.owner_home_dir)
    seen.clear()
    for _ in range(count):
        _persist(home)
        if seen:
            break
    print("restart", count, first, seen[0])
    assert int(seen[0][7:-5]) >= first - budgets.RETENTION_SCAN_SLICE_ENTRIES
    for _ in range(count):
        _persist(home)
        ready = scan._CURRENT_PIN_BUILDS.get(home.owner_home_dir)
        if ready and ready.value:
            break
    pins, complete = ready.value
    assert complete and {"R-000000-0", f"R-{count-1:06}-7"} <= pins.ids
    assert pins.paths.overlaps(home.owner_home_dir / "assets/ref-0.bin")
