"""Supervision reports each unreadable canonical row once per interval and still reads every row on every sweep."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg_dispatch
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import FailureType
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent


PROVIDER_FAILURE = FailureType.PROVIDER_TIMEOUT.value


def _owner_manager(tmp_path: Path, owner: str, monkeypatch) -> tuple[SubAgentManager, SimpleNamespace]:
    cfg = AgentConfig()
    home = home_paths(tmp_path / "home")
    home.owner_home_dir.mkdir(parents=True, exist_ok=True)
    if owner == "feishu":
        home = home_paths_with_owner(
            home, ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_synthetic_user_001"))
        )
    workspace = Path(runtime_paths_for_agent(cfg, home.owner_home_dir, home)["subagent_workspace"])
    store = ConversationStore(home.owner_home_dir / "conversations")
    manager = SubAgentManager(
        workspace, owner_id=home.owner_id, owner_home_dir=str(home.owner_home_dir), conversation_store=store
    )
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    agent = SimpleNamespace(
        config=cfg,
        tools=SimpleNamespace(workspace_root=home.owner_home_dir),
        root=home.owner_home_dir,
        subagents=manager,
        conversation_store=store,
    )
    return manager, agent


def _corrupt(manager: SubAgentManager, run_id: str) -> None:
    (manager.workspace / run_id / "task.json").write_text('{"id": "' + run_id + '", "status": "FAI', encoding="utf-8")


def _warnings(caplog) -> list[logging.LogRecord]:
    return [
        rec for rec in caplog.records
        if rec.levelno >= logging.WARNING
        and rec.name == capability_auto_sweep.__name__
        and "unreadable canonical row" in rec.getMessage()
    ]


def _ids(records: list[logging.LogRecord]) -> set[str]:
    return {run_id for rec in records for run_id in rec.getMessage().rsplit(": ", 1)[-1].split(",") if run_id}


@pytest.fixture
def started(monkeypatch) -> list[list[str]]:
    batches: list[list[str]] = []
    monkeypatch.setattr(
        bg_dispatch,
        "auto_start_tasks",
        lambda _agent, tasks, _params, **_kw: batches.append([str(t.id) for t in tasks])
        or {"status": "started", "run_ids": [str(t.id) for t in tasks], "reused_run_ids": []},
    )
    return batches


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_unreadable_rows_warn_once_per_interval_and_stay_visible(tmp_path, monkeypatch, caplog, started, owner):
    monkeypatch.setattr(capability_auto_sweep, "_SUPERVISION_UNREADABLE_WARNED", {})
    clock = [1000.0]
    monkeypatch.setattr(capability_auto_sweep.time, "monotonic", lambda: clock[0])
    manager, agent = _owner_manager(tmp_path, owner, monkeypatch)

    bad = []
    for idx in range(6):
        task = manager.create_run(goal=f"failed {idx}", thought="", plan=["run"], depth=1)
        task.status = ("FAILED", "TIMEOUT", "BLOCKED")[idx % 3]
        # A failure of the provider is started again, so the patrol has to read its record on every sweep.
        task.failure_type = PROVIDER_FAILURE
        manager.save(task)
        _corrupt(manager, task.id)
        bad.append(task)
    # A runnable row that is unreadable for a while, then repaired: it must never be hidden from dispatch.
    pending = manager.create_run(goal="pending", thought="", plan=["run"], depth=1)
    pending.status = "PENDING"
    manager.save(pending)
    _corrupt(manager, pending.id)

    with caplog.at_level(logging.WARNING, logger=capability_auto_sweep.__name__):
        results = [capability_auto_sweep.supervise_stalled_orphans(agent)]
        first = _warnings(caplog)
        caplog.clear()
        results += [capability_auto_sweep.supervise_stalled_orphans(agent) for _ in range(4)]
        repeats = _warnings(caplog)
    # Every sweep still reads and isolates every unreadable row (in each phase that selects it);
    #   only the log is deduplicated.
    counts = [int(r["canonical_row_load_errors"]) for r in results]
    assert counts == [counts[0]] * 5 and counts[0] >= 7
    assert started == []
    assert len(first) >= 1
    assert _ids(first) == {t.id for t in bad} | {pending.id}
    assert repeats == []

    # Repairing the runnable row makes it visible and dispatched on the very next sweep.
    manager.save(pending)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=capability_auto_sweep.__name__):
        repaired = capability_auto_sweep.supervise_stalled_orphans(agent)
    assert started == [[pending.id]]
    assert 6 <= int(repaired["canonical_row_load_errors"]) < counts[0]
    assert _warnings(caplog) == []

    # A newly unreadable row is reported on its own; the old ones stay quiet.
    extra = manager.create_run(goal="failed later", thought="", plan=["run"], depth=1)
    extra.status = "FAILED"
    extra.failure_type = PROVIDER_FAILURE
    manager.save(extra)
    _corrupt(manager, extra.id)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=capability_auto_sweep.__name__):
        capability_auto_sweep.supervise_stalled_orphans(agent)
    assert [rec.getMessage().rsplit(": ", 1)[-1] for rec in _warnings(caplog)] == [extra.id]

    # After the re-warn interval the rows that are still unreadable are reported again, once.
    clock[0] += capability_auto_sweep.SUPERVISION_UNREADABLE_REWARN_SECONDS
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=capability_auto_sweep.__name__):
        capability_auto_sweep.supervise_stalled_orphans(agent)
        again = _warnings(caplog)
        caplog.clear()
        capability_auto_sweep.supervise_stalled_orphans(agent)
        assert _warnings(caplog) == []
    assert _ids(again) == {t.id for t in bad} | {extra.id}


def test_memo_is_bounded(monkeypatch):
    memo: dict[tuple[str, str], float] = {}
    monkeypatch.setattr(capability_auto_sweep, "_SUPERVISION_UNREADABLE_WARNED", memo)
    monkeypatch.setattr(capability_auto_sweep, "_SUPERVISION_UNREADABLE_MEMO_ENTRIES", 3)
    for idx in range(10):
        assert capability_auto_sweep._unreadable_warning_due("current", f"run-{idx}", 1.0) is True
        assert len(memo) <= 3
    assert capability_auto_sweep._unreadable_warning_due("current", "run-9", 2.0) is False
