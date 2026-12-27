"""工作区换件只重读当前原件。状态、摘要和索引分别验证。"""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_tasks, task_promotion
from agent_py_agent.agent.gateway_parts import read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space import kept_files, run_workspace
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, _reply, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_tool_turn_workspace import _complete, _promote, _question
from agent_py_agent.tests.test_workspace_first_registration import _submit


@pytest.mark.parametrize("kind", ["main", "user"])
def test_large_active_state_after_replacement(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    state = root / "work/state.json"
    current = json.loads(state.read_bytes())
    counts = []
    read = task_promotion._current_workspace
    load = env.store.tasks.load
    events = []

    def observe(*args):
        events.append("workspace")
        return read(*args)

    def loaded(key):
        events.append("task")
        return load(key)

    monkeypatch.setattr(task_promotion, "_current_workspace", observe)
    monkeypatch.setattr(env.store.tasks, "load", loaded)
    for n in (200, 2000):
        _replace_state(state, current, n)
        events.clear()
        assert _promote(env).task_id == env.task
        counts.append(events.copy())
        for _ in range(4):
            assert _promote(env) is True
        assert events == counts[-1]
        refreshed = json.loads(state.read_bytes())
        assert refreshed["updated_at"] >= current["updated_at"]
        assert refreshed == dict(current, updated_at=refreshed["updated_at"])
    assert counts[0] == counts[1] and counts[0].count("workspace") == 1 and "task" in counts[0]
    state.write_text(json.dumps(dict(current, primary_run_id="another-run"), ensure_ascii=False))
    assert _promote(env).task_id == env.task
    assert json.loads(state.read_bytes())["primary_run_id"] == env.params.run_id
    assert _complete(env)
    final = json.loads(state.read_bytes())
    assert final["status"] == "DONE" and final["artifact_refs"] == current["artifact_refs"]


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("errors", ["index", "summary", "both"])
def test_independent_index_and_summary(tmp_path, monkeypatch, kind, errors, caplog):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    summary = root / "work/summaries/current_summary.md"
    summary.parent.mkdir()
    summary.write_text("- status: RUNNING\n- current_step: RUNNING\n保留摘要正文\n")
    calls = []
    publish = store_tasks._publish_task_workspace_index
    write = store_tasks._sync_task_workspace_summary_status

    def index(*args):
        calls.append("index")
        if errors in ("index", "both"):
            raise OSError("索引不可用")
        return publish(*args)

    def sync(*args):
        calls.append("summary")
        if errors in ("summary", "both"):
            raise OSError("摘要不可用")
        return write(*args)

    with monkeypatch.context() as patch:
        patch.setattr(store_tasks, "_publish_task_workspace_index", index)
        patch.setattr(store_tasks, "_sync_task_workspace_summary_status", sync)
        assert _complete(env)
    assert calls == ["index", "summary"]
    assert ("索引不可用" in caplog.text) == (errors != "summary")
    assert ("摘要不可用" in caplog.text) == (errors != "index")
    if errors == "both":
        assert caplog.text.index("索引不可用") < caplog.text.index("摘要不可用")
    done = "- status: DONE\n- current_step: DONE\n保留摘要正文\n"
    assert (summary.read_text() == done) == (errors == "index")
    env.store.tasks.update_status({"task_id": env.task, "status": "completed"})
    assert summary.read_text() == done


def _replace_state(state, current, n):
    current["child_run_ids"] = [f"child-{i}" for i in range(n)]
    current["artifact_refs"] = [{"run_id": key, "summary": "已交付" * 174} for key in current["child_run_ids"]]
    tmp = state.with_suffix(".new")
    tmp.write_text(json.dumps(current, ensure_ascii=False))
    tmp.replace(state)
    if n == 2000:
        assert state.stat().st_size >= 3 * 1024 * 1024


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_real_tool_after_large_state_change(tmp_path, monkeypatch, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        rid, pending, _ = _submit(paths, owner, "依次查看四个目录")
        person = request_worker._resolve_request_agent(agent, read_json_file(pending))
        directories = [person.home_paths.owner_home_dir / "workspace" / f"list-{i}" for i in range(4)]
        for directory in directories:
            directory.mkdir(parents=True)
        model = _Model(None)
        execute = ListFilesTool.execute
        read = run_workspace.read_workspace_state_bytes
        observed, calls = [], []

        def reply(request):
            answer = model(request)
            if 1 <= model.main_calls <= len(directories):
                path = directories[model.main_calls - 1]
                return _reply(request.payload, None, ("list_files", {"path": str(path)}), next(model.ids))
            return answer

        def counted(home, path):
            data = read(home, path)
            observed.append(len(data))
            return data

        def inspect(tool, params):
            result = execute(tool, params)
            calls.append((result.ok, tuple(observed)))
            observed.clear()
            if len(calls) <= 2:
                state = Path(person.conversation_store.tasks.load(rid).task_path) / "work/state.json"
                _replace_state(state, json.loads(state.read_bytes()), 200 if len(calls) == 1 else 2000)
            return result

        monkeypatch.setattr(run_workspace, "read_workspace_state_bytes", counted)
        monkeypatch.setattr(ListFilesTool, "execute", inspect)
        monkeypatch.setattr(http, "post_json", reply)
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        answer = read_json_file(paths.terminal / pending.name)["terminal_response"]
        assert answer["ok"] and "RESUMED" in answer["response"], answer
        assert [ok for ok, _ in calls] == [True] * 4, calls
        assert [len(values) for _, values in calls[1:]] == [2, 2, 0], calls
        assert calls[2][1][0] >= 3 * 1024 * 1024
        root = Path(person.conversation_store.tasks.load(rid).task_path)
        state = json.loads((root / "work/state.json").read_bytes())
        assert state["status"] == "DONE" and len(state["child_run_ids"]) == 2000


@pytest.mark.parametrize("kind", ["main", "user"])
def test_workspace_state_replaced_during_read(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    path = Path(_promote(env).task_path) / "work/state.json"
    original = json.loads(path.read_bytes())
    lstat = Path.lstat
    swapped = []

    def change_name(target):
        if target == path and not swapped:
            swapped.append(target)
            _replace_state(path, original, 200)
        return lstat(target)

    monkeypatch.setattr(Path, "lstat", change_name)
    with pytest.raises(ValueError, match="任务状态在读取时变化"):
        run_workspace.read_workspace_state_bytes(env.owner, path)
    assert json.loads(path.read_bytes()) == original


@pytest.mark.parametrize("kind", ["main", "user"])
def test_state_open_checks_all_components(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    state = root / "work/state.json"
    original = json.loads(state.read_bytes())
    read = run_workspace.read_workspace_state_bytes
    opening = os.open

    def observed(path, flags, *args, **kwargs):
        calls.append(Path(path).name)
        return opening(path, flags, *args, **kwargs)

    for n in (200, 2000):
        _replace_state(state, original, n)
        with monkeypatch.context() as patch:
            calls = []
            patch.setattr(os, "open", observed)
            assert json.loads(read(env.owner, state)) == original
            if os.__dict__.get("O_NOFOLLOW_ANY"):
                assert calls == ["state.json"]
                patch.delattr(os, "O_NOFOLLOW_ANY")
                calls.clear()
                assert json.loads(read(env.owner, state)) == original
                assert calls == ["work", "state.json"]
    hard = state.with_suffix(".copy")
    os.link(state, hard)
    with pytest.raises((OSError, ValueError)):
        read(env.owner, state)
    hard.unlink()
    retained = root / "retained"
    state.parent.rename(retained)
    state.parent.symlink_to(retained, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        read(env.owner, state)
    with pytest.raises(ValueError):
        read(env.owner, root / ".." / root.name / "retained/state.json")
