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
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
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


def test_new_reference_in_an_already_scanned_page_survives_all_four_lanes(home, monkeypatch, request):
    from agent_py_agent.agent.user_space.owner_maintenance import (
        _lane_deletion_safe,
        _record_pin_pacing,
        apply_owner_retention,
    )

    _fill(home, 1000)
    targets = _targets(home)
    seen = set()
    read = kept_files.read_with_stat

    def observe(path, **kwargs):
        if path.parent.name == "threads":
            seen.add(path.name)
        return read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", observe)
    names = ("tool_outputs", "asset_auxiliary", "subagents", "session_task_payloads")
    for _ in range(500):
        report = apply_owner_retention(home, now=targets[0])
        assert not any(_lane_deletion_safe(kind, report, home) for kind in names)
        if len(seen) > 128:
            break
    assert "thread_000000.json" in seen
    _thread(home, 0, [str(targets[2])])
    progress = []
    for _ in range(1000):
        report = apply_owner_retention(home, now=targets[0])
        assert report.applied and not report.load_errors
        if not report.scan_partial:
            break
        if report.scan_cursor["pins:projection"]["phase"] == "discovery":
            payload = {"retention_scan_partial": True}
            _record_pin_pacing(report, payload, {}, None)
            progress.append(payload["retention_pin_pacing"]["validated"])
    assert len(set(progress)) > 1
    assert all(_lane_deletion_safe(kind, report, home) for kind in names)
    projection = scan._CURRENT_PIN_BUILDS[home.owner_home_dir]
    assert projection.value[0].protects(targets[2], [])
    assert len(projection.sources) < 128
    # 到这一步已按实钟通过全局门。各通道沿用子代理合同的逻辑钟，只核实删除回执和磁盘结果。
    request.getfixturevalue("product_clock")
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


@pytest.mark.parametrize("change", ["body", "log", "missing", "damaged"])
def test_only_intact_pages_of_the_same_generation_can_resume(home, change):
    _fill(home, 1000)
    root = home.owner_home_dir
    path = root / "conversations/threads/thread_000000.json"
    checkpoint = home.owner_compact_dir / "conversations/thread_000000.jsonl"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_text('{"source_refs":["before-log"]}\n')
    row = json.loads(kept_files.read_with_stat(path)[0])
    row["compact_checkpoint_id"] = "saved"
    kept_files.write(path, json.dumps(row).encode(), durable=False)
    for _ in range(128):
        cursor = _persist(home).scan_cursor["pins:projection"]
        if cursor.get("page_epoch"):
            break
    assert cursor.get("page_epoch")
    scan.release_owner_pin_builds(root)
    if change == "body":
        _thread(home, 0, ["new-body"])
    elif change == "log":
        checkpoint.write_text('{"source_refs":["new-log"]}\n')
    elif change == "missing":
        with kept_files.transaction(root, scope="user", durable=False) as db:
            db.execute("DROP TABLE retention_pin_steps")
    else:
        with kept_files.transaction(root, scope="user", durable=False) as db:
            db.execute("UPDATE retention_pin_steps SET page=x'00' WHERE slot=0")
        for _ in range(32):
            with budgets.cursor_pass(home):
                report = scan.build_retention_plan(home=home, candidates=CandidateService(home.owner_memory_candidates_jsonl),
                                                   scan_cursor=budgets.load_scan_cursor(home),
                                                   scan_budget=budgets.RetentionScanBudget.default())
                budgets.save_scan_cursor(home, report.scan_cursor)
            if report.errors:
                break
        assert report.errors[0].error_code == "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"
        assert not report.actions and root not in scan._CURRENT_PIN_BUILDS
    for _ in range(512):
        report = _persist(home)
        if not report.scan_partial:
            break
    assert not report.scan_partial
    pins, complete = scan._CURRENT_PIN_BUILDS[root].value
    assert complete and {"R-000000-0", "R-000999-7"} <= pins.ids
    assert ("before-log" in pins.ids) == (change in {"missing", "damaged"})
    assert ("new-log" in pins.ids) == (change == "log")
    assert ("new-body" in pins.ids) == (change == "body")
    with kept_files.read_leaf(root, "user") as db:
        assert db.execute("SELECT count(*) FROM retention_pin_steps").fetchone()[0] == 0


def test_confirmed_removal_cannot_cover_a_write_in_the_same_thread_directory(home, monkeypatch):
    from agent_py_agent.agent.memory_store.retention import apply_owner_retention

    _fill(home, 1000)
    root = home.owner_home_dir
    expired = root / "conversations/threads/thread_000000.json"
    row = json.loads(kept_files.read_with_stat(expired)[0])
    instant = datetime.now(timezone.utc)
    row["updated_at"] = instant.timestamp() - 400 * 86400
    kept_files.write(expired, json.dumps(row).encode(), durable=False)
    record = scan.record_retention_removals
    writes = []

    def after_delete(home, action, result, *, member=None):
        if action.path == expired and result.status == "trashed":
            writes.append(_thread(home, 1, ["between-remove-and-receipt"]))
        record(home, action, result, member=member)

    monkeypatch.setattr(scan, "record_retention_removals", after_delete)
    for _ in range(512):
        report = apply_owner_retention(home, now=instant)
        assert not report.load_errors
        if writes:
            break
    assert len(writes) == 1 and kept_files.read_with_stat(expired) is None
    pins = _finish(home)
    assert "between-remove-and-receipt" in pins.ids
    assert len(scan._CURRENT_PIN_BUILDS[root].sources) < 128
