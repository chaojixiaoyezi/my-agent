"""复现一个根尚未完成规范提交时，另一个根沿原索引入口读准备数据。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.subagents.manager import SubAgentManager, creation_run_index
from agent_py_agent.agent.subagents.services.base import CreateRunParams
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)
from agent_py_agent.agent.subagents.services.task_workspace_adapter import (
    sync_task_workspace_fields,
)


def test_root_scoped_create_queries_do_not_recover_other_root_pending(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import json_io

    if json_io.fcntl is None:
        pytest.skip("此平台的原文件锁安全降级为项目排他")
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    index = manager.persistence.run_index
    first = manager.base_service.prepare_run(
        params=CreateRunParams(goal="First", thought="", plan=[], parent_id="root-a", root_id="root-a"),
    ).task
    second = manager.base_service.prepare_run(
        params=CreateRunParams(goal="Second", thought="", plan=[], parent_id="root-b", root_id="root-b"),
    ).task
    for task in (first, second):
        sync_task_workspace_fields(manager.workspace, task)
    first_pending, both_observed = Event(), Event()

    def unexpected_recovery(**_):
        pytest.fail("根锁内不允许启动项目级恢复")

    monkeypatch.setattr(manager.persistence, "recover_pending_run_index", unexpected_recovery)

    def hold_first():
        with manager.root_creation_guard("root-a"):
            index.mark_pending(first.id, task=first)
            first_pending.set()
            assert both_observed.wait(15)
            assert creation_run_index(manager).next_system_index("root-c", 1) == 1
            index.upsert(first)

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(hold_first)
        if not first_pending.wait(15):
            worker.result(timeout=1)
            pytest.fail("第一个根未登记耐久 pending")
        try:
            with manager.root_creation_guard("root-b"):
                current = creation_run_index(manager)
                assert current.next_system_index("root-b", 1) == 1
                assert current.active_child_ids("root-b") == []
                index.mark_pending(second.id, task=second)
                assert current.known_ids([first.id, second.id]) == {first.id, second.id}
                assert current.active_counts({"root-b"}) == (2, 1)
                assert current.request_ids_with_pending({"root-b"}, "", None) == ([], [second.id])
                assert current.request_ids_with_pending({"root-c"}, "", None) == ([], [])
                with pytest.raises(SubagentRunIndexUnavailable, match="requested parent"):
                    current.next_system_index("root-b", 1)
                index.upsert(second)
        finally:
            both_observed.set()
        worker.result(timeout=5)
    assert index.active_counts()[0] == 2
    assert index.known_ids([first.id, second.id]) == {first.id, second.id}


def test_legacy_unscoped_pending_stays_unknown_and_blocks_create_numbers(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    index = manager.persistence.run_index
    index.mark_pending("legacy-unscoped")
    with manager.root_creation_guard("root-b"):
        reader = creation_run_index(manager)
        assert reader.request_ids_with_pending({"root-b"}, "", None) == ([], ["legacy-unscoped"])
        with pytest.raises(SubagentRunIndexUnavailable, match="requested parent"):
            reader.next_system_index("root-b", 1)
