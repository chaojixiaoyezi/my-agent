"""普通同户 run 读取：历史摘要可复用，确有重复详情才留完整数据。"""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentRunSummary
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_bench755")])
def manager(tmp_path, request):
    home = ensure_owner_home(ensure_my_agent_home(tmp_path / "app").root, request.param)
    workspace = home.home_dir / "workspace"
    return SubAgentManager(
        workspace / "runtime" / "subagents", workspace_root=workspace,
        owner_id=home.owner_id, owner_home_dir=str(home.home_dir), owner_scope_root=str(home.home_dir),
    )


def _aged_paths(manager, task):
    locator = manager.workspace / task.id / "task.json"
    canonical = Path(task.agent_run_workspace_dir) / "canonical_state.json"
    mtime = time.time_ns() - 10_000_000_000
    for path in (locator, canonical):
        os.utime(path, ns=(path.stat().st_atime_ns, mtime))
    return locator, canonical


def test_terminal_has_scalar_only_until_current_generation_detail_repeats(manager):
    ended = manager.create_run(goal="Summarize the synthetic oak inventory.")
    ended.status = "DONE"
    ended.result = "A dozen identical stock rows were verified. " * 950
    manager.save(ended)
    files = _aged_paths(manager, ended)
    active = manager.create_run(goal="Check the second stock basket.")
    _aged_paths(manager, active)
    before = [p.read_bytes() for p in files]
    service = manager.persistence

    with patch.object(service, "load", wraps=service.load) as native_load:
        first = manager.list_runs_by_ids_report([ended.id, active.id])
        assert not first.load_errors
        results = {row.id: row for row in first.runs}
        assert results[ended.id].result == ended.result and results[ended.id].owner == manager.owner_id
        assert isinstance(service._run_cache[ended.id][1], SubAgentRunSummary)
        assert isinstance(service._run_cache[active.id][1], SubAgentTask)
        assert native_load.call_count == 2

        summary = manager.list_run_summaries_report()
        assert not summary.load_errors and {row.id for row in summary.runs} == {ended.id, active.id}
        assert native_load.call_count == 2
        assert isinstance(service._run_cache[ended.id][1], SubAgentRunSummary)

        second = manager.list_runs_for_root_report(ended.root_id or ended.id)
        assert not second.load_errors and len(second.runs) == 1
        assert second.runs[0].result == ended.result
        assert native_load.call_count == 3
        assert isinstance(service._run_cache[ended.id][1], SubAgentTask)
        second.runs[0].result = "Only this copy changed."
        assert manager.list_runs_by_ids_report([ended.id]).runs[0].result == ended.result
        assert native_load.call_count == 3

    assert [p.read_bytes() for p in files] == before


def test_normal_save_replaces_old_body_and_missing_canonical_stays_typed(manager):
    task = manager.create_run(goal="Finish a normal synthetic report.")
    _aged_paths(manager, task)
    assert manager.list_runs_by_ids_report([task.id]).runs[0].status == "PLANNING"
    assert isinstance(manager.persistence._run_cache[task.id][1], SubAgentTask)

    task.status = "DONE"
    task.result = "Inventory complete."
    manager.save(task)
    locator, canonical = _aged_paths(manager, task)
    authoritative = canonical.read_bytes()
    summary = manager.list_run_summaries_report()
    assert summary.runs[0].status == "DONE" and not summary.load_errors
    assert isinstance(manager.persistence._run_cache[task.id][1], SubAgentRunSummary)

    staged = canonical.with_suffix(".saved.json")
    canonical.rename(staged)
    unavailable = manager.list_runs_by_ids_report([task.id])
    assert not unavailable.runs
    error, = unavailable.load_errors
    assert error["run_id"] == task.id and error["error_type"] == "FileNotFoundError"
    assert error["context"] == "subagents.load_selected" and locator.exists()
    assert staged.read_bytes() == authoritative

    staged.rename(canonical)
    restored = manager.list_runs_by_ids_report([task.id])
    assert not restored.load_errors and restored.runs[0].result == "Inventory complete."
    assert canonical.read_bytes() == authoritative
