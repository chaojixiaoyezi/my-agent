"""少查几次、少等几次落盘之后，仍然要看到的新变化和断电后仍然要接得上的东西。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import selection_refresh
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts import http_handlers, request_execution, workspace_scope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files, storage_migration
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests.test_ask_flush import _observe_commits
from agent_py_agent.tests.test_v13_w2_status_result_contract import Handler

_OWNERS = ("local/main", "providers/feishu/users/ou_repair")
_OTHER_PROCESS = """
import sys
from dataclasses import replace
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.user_space import kept_files
root, thread_id, field, value = sys.argv[1:]
with kept_files.writable_process_scope(True):
    store = ConversationStore(root)
    store.threads.write(replace(store.threads.require(thread_id), **{field: value}))
"""


# 函数用途: 按真实布局建一个人的会话库和一条会话。
def _person(tmp_path, owner):
    home = home_paths(tmp_path)
    root = home.root / "owners" / owner
    kept_files.enable_gateway_on_startup(home.root)
    store = ConversationStore(root / "conversations")
    return root, store, store.threads.create(owner_id=owner, owner_home=str(root), title="复核")


# 函数用途: 由另一个进程改会话的一个字段，本进程不会收到任何提示。
def _change_elsewhere(root, thread_id, field, value):
    subprocess.run([sys.executable, "-c", _OTHER_PROCESS, str(root / "conversations"), thread_id, field, value],
                   check=True, timeout=60)


@pytest.mark.parametrize("size", [100, 20_000])
# 函数用途: 长短两种问题都在查“处理中”之后、查“排队”之前被领走，回答仍是处理中，不能说没有这个请求。
def test_result_of_a_question_claimed_in_between(tmp_path, monkeypatch, size):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    request = {"id": "one", "kind": "ask", "user_id": "alice", "channel": "local", "prompt": "问" * size}
    waiting, running = paths.inbox / "one.json", paths.processing / "one.json"
    kept_files.write(waiting, json.dumps(request).encode())
    looked = []
    look = http_handlers._send_pending_state

    # 函数用途: 第一次看“处理中”没有之后，请求恰好被领走。
    def claimed_after_first_look(handler, folder, state, access):
        found = look(handler, folder, state, access)
        looked.append((state, found))
        if len(looked) == 1:
            kept_files.move(waiting, running)
        return found

    monkeypatch.setattr(http_handlers, "_send_pending_state", claimed_after_first_look)
    monkeypatch.setattr(http_handlers, "_request_identity", lambda _: ("alice", None))
    monkeypatch.setattr(http_handlers, "_request_channel", lambda _: ("alice", "local"))
    handler = Handler({})
    handler.path = "/result/one"
    with sqlite_wakeup():
        http_handlers.handle_result(handler, SimpleNamespace(paths=paths, agent=None))
    assert looked[0] == ("processing", False)
    assert handler.reply[0] == 202 and handler.reply[1]["status"] == "processing", handler.reply


@pytest.mark.parametrize("owner", _OWNERS)
# 函数用途: 同一步里先看过会话，别的进程随后换目录或换档位，执行前的复核和下一次模型请求都用新值。
def test_looks_before_acting_see_other_processes(tmp_path, monkeypatch, owner):
    root, store, thread = _person(tmp_path, owner)
    agent = SimpleNamespace(conversation_store=store)
    current = SimpleNamespace(selection_source="user", thread_id=thread.thread_id, selection_thread_id="",
                              explicit_revision=thread.model_selection_last_explicit_revision)
    frozen = []
    monkeypatch.setattr(request_execution.request_context, "revalidated_request_workspace",
                        lambda agent, request, *, thread: thread)
    monkeypatch.setattr(selection_refresh, "current_model_selection", lambda agent: current)
    monkeypatch.setattr(selection_refresh, "model_dependency_lifetime_active", lambda agent: True)
    monkeypatch.setattr(selection_refresh, "_require_owner", lambda agent, thread: None)
    monkeypatch.setattr(selection_refresh, "_freeze_reasoning", lambda agent, params, thread: frozen.append(thread))
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    context = SimpleNamespace(agent=agent, request={workspace_scope.GATEWAY_WORKSPACE_RECEIPT_KEY: {}})
    with sqlite_wakeup():
        assert store.threads.load(thread.thread_id).title == "复核"
        _change_elsewhere(root, thread.thread_id, "title", "别处改过")
        assert request_execution._revalidate_gateway_execution_workspace(context, thread).title == "别处改过"
        _change_elsewhere(root, thread.thread_id, "title", "又改一次")
        assert selection_refresh.refresh_selected_model(agent, params) is params
    assert [item.title for item in frozen] == ["又改一次"]


@pytest.mark.parametrize("owner", _OWNERS)
# 函数用途: 断电后只剩空文件的任务记录当作没建过，重建后正常；写坏的记录仍然报错，不能当作没有。
def test_empty_task_record_is_no_record(tmp_path, owner):
    with kept_files.writable_process_scope(True):
        root, store, thread = _person(tmp_path, owner)
        request = {"thread_id": thread.thread_id, "task_id": "first", "goal": "核对"}
        store.tasks.bind(request)
        path = store.storage.task_path("first")
        assert store.tasks.load("first").thread_id == thread.thread_id
        os.truncate(path, 0)
        again = ConversationStore(root / "conversations")
        assert again.tasks.load("first") is None
        again.tasks.bind(request)
        assert again.tasks.load("first").goal == "核对"
        path.write_text('{"task_id": "fi', encoding="utf-8")
        with pytest.raises(DataCorruptionError):
            again.tasks.load("first")


@pytest.mark.parametrize("owner", _OWNERS)
def test_every_archive_revision_reaches_the_disk(tmp_path, monkeypatch, owner):
    synced = []
    sync = os.fsync

    # 函数用途: 记下等过落盘的是哪些文件。
    def note(fd):
        synced.append(os.fstat(fd).st_ino)
        return sync(fd)

    monkeypatch.setattr(os, "fsync", note)
    root = tmp_path / "owners" / owner
    path = storage_migration.manifest_path(root)
    for revision, domain in enumerate(("audit", "tools", "history"), 1):
        synced.clear()
        storage_migration.update_manifest(
            root, lambda data, name=domain: data["domains"].update({name: {"state": "detected"}}),
        )
        # 每次替换是新文件，文件和父目录都得等落盘。
        assert {path.stat().st_ino, path.parent.stat().st_ino} <= set(synced), revision
        assert storage_migration.read_manifest(root)["revision"] == revision
    assert set(storage_migration.read_manifest(root)["domains"]) == {"audit", "tools", "history"}


# 函数用途: 任务卡断电后是空的，编号从同目录的冻结身份里拿；两处都没有就不拿来续跑。
def test_resume_card_without_content(tmp_path):
    work = tmp_path / "tasks/2026-12-26/整理报告/work"
    work.mkdir(parents=True)
    (work / "task.yaml").write_bytes(b"")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=str(tmp_path)))
    (work / "run_workspace.json").write_text("{}", encoding="utf-8")
    assert _load_task_facts(agent, "task-7") is None
    (work / "run_workspace.json").write_text(json.dumps({"task_id": "task-7", "run_id": "run-7"}), encoding="utf-8")
    facts = _load_task_facts(agent, "task-7")
    assert (facts["task_id"], facts["run_id"]) == ("task-7", "run-7")


# 函数用途: 只登记在会话里的独立任务，登记那一次要等落盘，否则断电后列表里找不到它。
def test_independent_task_registration_waits(tmp_path, monkeypatch):
    with kept_files.writable_process_scope(True):
        _, store, thread = _person(tmp_path, "local/main")
        commits = []
        _observe_commits(monkeypatch, commits)
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": "alone", "goal": "独立任务"})
    waited = [stack for name, level, stack in commits if name == "runtime" and level == 2]
    assert any("update_thread_index" in stack for stack in waited), commits


# 函数用途: 产物清单断电后是空的，同一任务再开工时重写；写坏的留着不覆盖，已有的产物记录不丢。
def test_empty_artifact_list_is_written_again(tmp_path):
    from agent_py_agent.agent.user_space.run_workspace import (
        EnsureRunWorkspaceRequest,
        _activate_artifact_manifest,
    )

    path = tmp_path / "work/artifact_manifest.json"
    path.parent.mkdir()
    request = EnsureRunWorkspaceRequest(home=tmp_path, template="", task_name="报告", user_prompt="", owner_home=str(tmp_path),
                                        owner_id="local/main", task_id="task", run_id="run", request_id="request")
    path.touch()
    _activate_artifact_manifest(path, request)
    first = path.read_bytes()
    os.truncate(path, 0)
    _activate_artifact_manifest(path, request)
    assert json.loads(path.read_bytes())["artifacts"] == json.loads(first)["artifacts"] == []
    path.write_text("{", encoding="utf-8")
    _activate_artifact_manifest(path, request)
    assert path.read_text(encoding="utf-8") == "{"
