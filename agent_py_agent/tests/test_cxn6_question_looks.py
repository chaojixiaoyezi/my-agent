"""对照普通终端和飞书的大库；只数提问这一步，换件和撤权走原入口。"""
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_context as context
from agent_py_agent.agent.gateway_parts import request_history as history
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id
from agent_py_agent.tests.test_hist_question import _other_writer
from agent_py_agent.tests.test_hist_usage import _home


@pytest.fixture(params=["local", "feishu"])
def account(tmp_path, request):
    home = _home(tmp_path / "data", request.param)
    root = home.owner_home_dir
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(root / "workspace/runtime/workspaces" / _workspace_scope_id(root) / "conversations")
            thread = store.threads.get_or_create(dict(canonical_user_id="reader", owner_id=root.relative_to(home.root / "owners").as_posix(),
                                                       owner_home=str(root)))
            yield root, store, thread
        finally:
            kept_files.close_connections(root)


def _seed(root, store, thread, size):
    with kept_files.transaction(root, scope="user") as db:
        db.execute("WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   "INSERT INTO tasks(task_id,owner_id,thread_id,created_at,updated_at) "
                   "SELECT 'finished-'||i,?,'thread-'||i,i,i+1 FROM n", (size, thread.owner_id))
    runs = root / "runs"
    runs.mkdir(exist_ok=True)
    links = [ThreadTaskLink(thread.thread_id, f"gwreq-msg-{i:032x}", "确认", status="completed",
                            task_path=str(runs / "2026-12-27" / f"{i:024x}"), created_at=i)
             for i in range(size - 32, size)]
    store.storage.tasks_dir.mkdir(parents=True, exist_ok=True)
    for link in links:
        store.storage.task_path(link.task_id).write_text(json.dumps(link.to_dict()))
    thread = replace(thread, task_ids=tuple(link.task_id for link in links))
    store.threads.write(thread)
    return thread, links


@pytest.mark.parametrize("size", [4500, 45000])
def test_workspace_candidates_skip_run_records(account, size, monkeypatch):
    root, store, thread = account
    thread, links = _seed(root, store, thread, size)
    folders = {Path(link.task_path) for link in links}
    runs = root / "runs"
    visits = []
    original = os.lstat

    def watch(path, *args, **kwargs):
        if Path(path) in folders:
            visits.append(path)
        return original(path, *args, **kwargs)

    def read():
        errors = []
        with step_looks.one_step():
            candidates = context._gateway_recent_task_workspaces(
                store, thread, None, errors, request_id="current", owner_run_root=runs)
        assert not errors
        return [row["task_path"] for row in candidates]

    with monkeypatch.context() as counter:
        counter.setattr(os, "lstat", watch)
        assert read() == []
        first = len(visits)
        for folder in folders:
            folder.mkdir(parents=True)
        visits.clear()
        assert read() == []
        second = len(visits)
    project = root / "project"
    project.mkdir()
    alias = root.parents[2] / "moved-project"
    alias.symlink_to(project, target_is_directory=True)
    for candidate in (runs / ".." / "project", alias):
        record = replace(links[-1], task_path=str(candidate))
        _other_writer(store.storage.task_path(record.task_id), json.dumps(record.to_dict()).encode())
        assert read() == [str(project.resolve())]
    alias.unlink()
    alias.symlink_to(next(iter(folders)), target_is_directory=True)
    assert read() == []
    print(thread.owner_id, size, "运行目录", first, second)
    assert (first, second) == (0, 0)


@pytest.mark.parametrize("size", [4500, 45000])
def test_final_reply_checks_only_relevant_window(account, size, monkeypatch):
    root, store, thread = account
    thread, links = _seed(root, store, thread, size)
    request = SimpleNamespace(agent=SimpleNamespace(conversation_store=store), request={}, request_id="current",
                              on_chunk=None)
    turn = context.GatewayConversationContext(thread_id=thread.thread_id)
    messages = []
    monkeypatch.setattr(history, "_append_or_queue_gateway_assistant",
                        lambda _ctx, _turn, fields: messages.append(fields["content"]) is None)
    visits = []
    real = Path.stat
    records = {store.storage.task_path(link.task_id) for link in links}

    def watch(path, **options):
        if path in records:
            visits.append(path.name)
        return real(path, **options)

    task = links[-1]
    path = store.storage.task_path(task.task_id)
    store.tasks.context_report(thread.thread_id)
    with step_looks.one_step(), monkeypatch.context() as count:
        count.setattr(Path, "stat", watch)
        current, errors = context._gateway_task_links(store, thread.thread_id, context._GatewayLoadErrors())
        assert len(current) == 32 and not errors
        assert (task.task_id, "当前任务") in history.gateway_identifier_redactions(request, turn)
    first = len(visits)
    visits.clear()
    with step_looks.one_step(), monkeypatch.context() as count:
        count.setattr(Path, "stat", watch)
        history.persist_gateway_assistant_result(request, turn, SimpleNamespace(response="这次不引用历史任务。"))
    last = len(visits)
    _other_writer(path, json.dumps(replace(task, work_kind="audit").to_dict()).encode())
    with step_looks.one_step():
        history.persist_gateway_assistant_result(request, turn, SimpleNamespace(response="查看 " + task.task_id))
        history.persist_gateway_assistant_result(request, turn, SimpleNamespace(
            response="处理完毕", assistant_commentary_messages=["继续 " + task.task_id]))
    assert messages == ["这次不引用历史任务。", "查看 当前监控", "继续 当前监控", "处理完毕"]
    print(thread.owner_id, size, "开场和回复", first, last)
    assert (first, last) == (32, 0)


@pytest.mark.parametrize("size", [4500, 45000])
def test_first_task_page_is_immediately_visible(account, size, monkeypatch):
    root, store, thread = account
    thread, links = _seed(root, store, thread, size)
    path = store.storage.thread_path(thread.thread_id)
    directory = task_history.history_root(path)
    opened, read = [], task_history.read_bytes_beneath

    def observed(base, parts):
        if base == directory:
            opened.append(parts)
        return read(base, parts)

    def visible():
        rows, errors, warnings, _ = store.tasks.context_report(thread.thread_id)
        assert not errors and not warnings
        return [link.task_id for link in rows]

    ids = [link.task_id for link in links]
    with step_looks.one_step():
        with monkeypatch.context() as counter:
            counter.setattr(task_history, "read_bytes_beneath", observed)
            assert visible() == ids
        with locked_json_path(path):
            task_history.initialize(path, thread)
            task_history.remove(path, thread, ids[-1])
        assert visible() == ids[:-1]
    member = directory.joinpath(*task_history._member_parts(ids[-2]))
    _other_writer(member, json.dumps(dict(json.loads(member.read_bytes()), removed=True)).encode())
    with step_looks.one_step():
        assert visible() == ids[:-2]
    print(thread.owner_id, size, "无分页目录时读页", len(opened))
    assert not opened
