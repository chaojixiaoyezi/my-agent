"""完整问答的同步次数，以及工作区中途停止的恢复。"""
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.owner_activity_index import register_gateway_root_for_home
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.user_space import run_workspace as workspace
from agent_py_agent.tests import test_ask_flush as ask
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS, _history
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _FEISHU_USER


@pytest.mark.parametrize("owner", _OWNERS)
def test_workspace_publication_failure(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    root = home / "runs/2026-12-26/first"
    request = workspace.EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="first", user_prompt="记录",
        request_id="request", task_id="task", run_id="run", owner_id=owner, owner_home=str(home),
        delivery_contract={"output_dir": "before"},
    )
    syncs = []
    sync = os.fsync
    publish = json_io._replace_with_retry

    def count(fd):
        syncs.append(os.fstat(fd).st_ino)
        sync(fd)

    def interrupt(stage, path, **options):
        if path.name == "state.json":
            raise InterruptedError("状态未发布")
        publish(stage, path, **options)

    monkeypatch.setattr(os, "fsync", count)
    with monkeypatch.context() as patch:
        patch.setattr(json_io, "_replace_with_retry", interrupt)
        with pytest.raises(InterruptedError, match="状态未发布"):
            workspace.activate_run_workspace(root, request)
    work = root / "work"
    if os.name != "nt":
        assert work.stat().st_ino in syncs
    assert not (work / "state.json").exists()
    restored = workspace.activate_run_workspace(root, replace(request, delivery_contract={"output_dir": "after"}))
    assert restored.delivery_contract == request.delivery_contract
    assert json.loads(restored.state_json.read_bytes())["primary_run_id"] == "run"
    syncs.clear()
    fresh = workspace.activate_run_workspace(root.with_name("next"), request)
    # 冻结身份等落盘，初态可由身份和运行账重建，不另等一次。
    assert syncs == [fresh.workspace_json.stat().st_ino] + (
        [] if os.name == "nt" else [fresh.work_dir.stat().st_ino])
    if os.name != "nt":
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (fresh.workspace_json, fresh.state_json))


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_question(tmp_path, monkeypatch, channel):
    agent = ask._owner_agent(tmp_path, channel)
    paths = ask.gateway_paths(agent)
    register_gateway_root_for_home(agent.home_paths.root, paths.root)
    with ask.kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        ask.kept_files.enable_gateway_on_startup(paths.root)
        ask.ensure_gateway_folders(paths)
        monkeypatch.setattr(ask.http, "post_json", ask._Model(None))
        ask._question(agent, paths, channel, pool, "准备就绪")
        monkeypatch.setattr(ask.http, "post_json", ask._Append(["首行"]))
        ask._question(agent, paths, channel, pool, "在工作区 fixture.txt 追加首行")
        home = agent.home_paths.root / "owners" / ("local/main" if channel == "tui" else
                                                 f"providers/feishu/users/{_FEISHU_USER}")
        commits = []
        ask._observe_commits(monkeypatch, commits)
        calls = ask._sync_count(monkeypatch)
        results = []
        # 每档都覆盖大事务触发检查点后的首次写和接下来的常规写。
        for i in range(1, 5):
            if i == 1:
                _history(home, 0, 45_000)
            if i == 3:
                _history(home, 45_000, 450_000)
            model = ask._Append([f"第{i}行"], offset=i)
            monkeypatch.setattr(ask.http, "post_json", model)
            commits.clear()
            calls.clear()
            rid = ask._question(agent, paths, channel, pool, f"在工作区 fixture.txt 追加第{i}行")
            results.append((sum(level == 2 for _, level, _ in commits), len(calls)))
            assert model.main_calls == 2
            terminal = ask.read_json_file(paths.terminal / f"{rid}.json")
            root = Path(terminal["conversation_runtime"]["task_path"])
            assert root.is_relative_to(home)
            record, = registry.latest_artifact_records(root).values()
            assert Path(record.path).read_text().endswith(f"第{i}行\n")
            assert locator.lookup(home, record.artifact_id) == (str(root.relative_to(home)), record.run_id, record.task_id)
        print(channel, results)
        person = ask.request_worker._resolve_request_agent(agent, terminal)
        with locator.connection(home) as db:
            db.execute("DELETE FROM refs WHERE artifact_id=?", (record.artifact_id,))
        assert locator.lookup(home, record.artifact_id) is None
        for _ in range(2):
            page = locator.discover_main(home, person.conversation_store, person.home_paths.owner_id,
                                         person.subagents.runtime_db)
            assert page["examined"] <= 4
            if page["coverage"] != "partial":
                break
        assert locator.lookup(home, record.artifact_id) == (str(root.relative_to(home)), record.run_id, record.task_id), page
        assert results == [(8, 4 if os.name != "nt" else 3)] * 4
        retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
