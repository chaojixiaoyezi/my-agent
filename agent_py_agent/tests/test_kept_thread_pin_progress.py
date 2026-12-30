"""入库线程采用真实的个人库、维护游标和删除入口。"""
from __future__ import annotations

import json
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
    thread = ConversationThread(name, "probe", owner_id=home.owner_id, metadata={"source_refs": refs})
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
