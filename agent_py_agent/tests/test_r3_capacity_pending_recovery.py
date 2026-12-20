"""协调者使用同一规范来源和短提交门逐条恢复中断发表。"""
from __future__ import annotations

import json
import os
import threading
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path, write_private_json_file_atomic
from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService


@pytest.fixture
def pending(tmp_path, monkeypatch):
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda self, **kw: None)
    workspace = tmp_path / "runs"
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    task = manager.create_run(goal="在规范提交与索引发表之间恢复")
    manager.persistence.run_index.mark_pending(task.id, task=task)
    # 冷 C 只有已登记的项目路径与原创建锁，不启动执行宿主或后台库存线程。
    service = SubAgentPersistenceService(
        SimpleNamespace(workspace=workspace, creation_guard=partial(subagent_creation_guard, workspace)),
        start_maintenance=False,
    )
    return service, task


def test_cold_pending_repairs_missing_locator_in_gate_only(pending, monkeypatch):
    service, task = pending
    locator = service.workspace / task.id / "task.json"
    locator.unlink()

    def forbid_scan(*args):
        pytest.fail("不应枚举运行历史")

    monkeypatch.setattr(os, "scandir", forbid_scan)

    class Revoked(Exception):
        pass

    def denied(operation):
        raise Revoked

    with pytest.raises(Revoked):
        service.backfill_run_index(commit=denied)
    assert not locator.exists() and service.run_index.pending_record(task.id)
    calls = []

    def publish(operation):
        assert not calls
        calls.append(1)
        return operation()

    report = service.backfill_run_index(commit=publish)
    assert (report["recovered"], report["discarded"], report["errors"], report["pending"]) == (1, 0, [], False)
    assert calls == [1] and service.run_index.pending_record(task.id) is None
    assert service.load(task.id).id == task.id


def test_intervening_canonical_replace_keeps_pending_until_next_slice(pending):
    service, task = pending
    canonical = Path(task.agent_run_workspace_dir) / "canonical_state.json"

    def change_before(operation):
        data = json.loads(canonical.read_bytes())
        data["status"] = "DONE"
        write_private_json_file_atomic(canonical, data)
        return operation()

    assert service.recover_pending_run_index(commit=change_before)["recovered"] == 0
    assert service.run_index.pending_record(task.id) is not None
    assert service.recover_pending_run_index(commit=lambda op: op())["recovered"] == 1
    assert service.run_index.active_counts()[0] == 0


def test_legacy_pending_and_contended_locator(pending):
    service, task = pending
    service.recover_pending_run_index()
    service.run_index.mark_pending(task.id)
    locator = service.workspace / task.id / "run.json"
    earlier = service.workspace / task.id / "task.json"
    changed = json.loads(earlier.read_bytes())
    changed["status_mirror"] = "outdated"
    write_private_json_file_atomic(earlier, changed)
    locator.unlink()
    entered, release = threading.Event(), threading.Event()

    def hold_locator():
        with locked_json_path(locator):
            entered.set()
            assert release.wait(10)

    holder = threading.Thread(target=hold_locator)
    holder.start()
    try:
        assert entered.wait(5)
        with pytest.raises(BlockingIOError):
            service.recover_pending_run_index(commit=lambda op: op())
        assert service.run_index.pending_record(task.id) is not None and not locator.exists()
        assert json.loads(earlier.read_bytes()) == changed
    finally:
        release.set()
        holder.join(5)
    assert service.recover_pending_run_index(commit=lambda op: op())["recovered"] == 1
    assert json.loads(locator.read_bytes())["run_id"] == task.id


def test_only_proven_unpublished_is_discarded(tmp_path, monkeypatch):
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda self, **kw: None)
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    index = manager.persistence.run_index
    mark_pending = index.mark_pending
    interrupted = []

    def interrupt(run_id, *, task):
        # 正文已写到私有目录。占位提交后、目录发布前中断，恢复才有可判定的首存凭据。
        mark_pending(run_id, task=task)
        interrupted.append(run_id)
        assert not (Path(task.agent_run_workspace_dir) / "canonical_state.json").exists()
        raise OSError("首次发表前掉电")

    with monkeypatch.context() as failure, pytest.raises(OSError, match="首次发表"):
        failure.setattr(index, "mark_pending", interrupt)
        manager.create_run(goal="没有规范正文的首存")
    assert index.pending_record(interrupted[0])[2] == 0
    index.mark_pending("legacy-unknown")
    seen = []

    def commit(operation):
        seen.append(True)
        return operation()

    report = manager.persistence.recover_pending_run_index(commit=commit)
    assert seen == [True] and report == {
        "recovered": 0, "discarded": 1, "errors": [{"run_id": "legacy-unknown", "error_type": "FileNotFoundError"}],
    }
    assert index.pending_record(interrupted[0]) is None
    assert index.pending_record("legacy-unknown") is not None


def test_pending_locator_repair_does_not_hold_index_writer(pending, monkeypatch):
    from agent_py_agent.agent.subagents.services.persistence import service as persistence

    service, task = pending
    locator = service.workspace / task.id / "task.json"
    locator.unlink()
    write = persistence.write_private_json_file_atomic_unlocked
    repaired = []

    def verify_while_writing(path, payload):
        # 原 SQLite 写者在此仍可用，且原 pending 尚未被清除。
        with service.run_index.connect(write=True) as db:
            assert db.execute("SELECT pending FROM runs WHERE run_id=?", (task.id,)).fetchone() == (1,)
        write(path, payload)
        repaired.append(path)

    monkeypatch.setattr(persistence, "write_private_json_file_atomic_unlocked", verify_while_writing)
    report = service.recover_pending_run_index(commit=lambda op: op())
    assert report["recovered"] == 1 and locator in repaired
    assert service.run_index.pending_record(task.id) is None
