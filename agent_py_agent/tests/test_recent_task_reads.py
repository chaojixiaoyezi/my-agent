"""同一步的会话窗口只看一遍，跨等待、换件和打包仍按原件优先。"""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.conversation.task_history import PAGE_SIZE
from agent_py_agent.agent.gateway_parts import request_context as context
from agent_py_agent.agent.gateway_parts import request_history as history
from agent_py_agent.agent.user_space import task_record_pack
from agent_py_agent.tests import test_fr_monitor_task_record_pack as monitor
from agent_py_agent.tests.test_tool_turn_workspace import _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_recent_window_and_public_reply(tmp_path, monkeypatch, kind, size):
    env = _question(tmp_path, kind, size)
    tasks, storage = env.store.tasks, env.store.storage
    request = SimpleNamespace(agent=env.agent, request={}, request_id=env.task, on_chunk=None)
    turn = context.GatewayConversationContext(thread_id=env.thread)
    report, stat, lstat = tasks.context_report, Path.stat, Path.lstat
    recent, errors, warnings, _ = report(env.thread)
    assert len(recent) == PAGE_SIZE and not errors and not warnings
    files = {storage.task_path(link.task_id) for link in recent}
    looks, windows, messages = [], [], []

    def counted(path, **kwargs):
        if path in files:
            looks.append(path.name)
        return stat(path, **kwargs)

    def existence(path):
        if path in files:
            looks.append(path.name)
        return lstat(path)

    def window(*args, **kwargs):
        windows.append(kwargs.get("recent_limit", PAGE_SIZE))
        return report(*args, **kwargs)

    def save(ctx, conversation, fields):
        messages.append(fields["content"])
        return True

    monkeypatch.setattr(Path, "stat", counted)
    monkeypatch.setattr(Path, "lstat", existence)
    monkeypatch.setattr(tasks, "context_report", window)
    monkeypatch.setattr(history, "_append_or_queue_gateway_assistant", save)
    last = recent[-1].task_id
    with step_looks.one_step():
        links, errors = context._gateway_task_links(env.store, env.thread, context._GatewayLoadErrors())
        assert links == recent and not errors
        assert (last, "当前任务") in history.gateway_identifier_redactions(request, turn)
        assert tasks.context_report(env.thread, recent_limit=20)[0] == recent[-20:]
    first = len(looks), windows.copy()
    path = storage.task_path(last)
    path.write_text(json.dumps(dict(recent[-1].to_dict(), work_kind="audit")))
    looks.clear()
    windows.clear()
    with step_looks.one_step():
        result = SimpleNamespace(response="结果 " + last, assistant_commentary_messages=["进度 " + last])
        history.persist_gateway_assistant_result(request, turn, result)
    print(kind, size, first, len(looks), windows)
    # 变过的原件读完还要复查指纹，其他记录只看一次。
    assert first == (PAGE_SIZE, [PAGE_SIZE, 20]) and windows == [PAGE_SIZE]
    assert len(looks) == PAGE_SIZE + 1 and looks.count(path.name) == 2
    assert len(messages) == 2 and all("当前监控" in text and last not in text for text in messages)

    gone, empty, bad = [storage.task_path(link.task_id) for link in recent[-4:-1]]
    original = gone.read_bytes()
    gone.unlink()
    empty.write_bytes(b"")
    bad.write_bytes(b"{")
    error = tasks.load_report(bad.stem)[1]
    batches, read = [], user_space.read_packed_task_files

    def packed(paths, **kwargs):
        batches.append(tuple(paths))
        return read(paths, **kwargs)

    monkeypatch.setattr(user_space, "read_packed_task_files", packed)
    with step_looks.one_step():
        links, errors, warnings, _ = report(env.thread)
        assert errors == [error] and error["error_type"] == "JSONDecodeError"
        assert [item["id"] for item in warnings] == [gone.stem, empty.stem]
        assert report(env.thread, recent_limit=20)[0] == links[-17:]
    assert batches == [(gone, empty)]
    gone.write_bytes(original)
    with step_looks.one_step():
        assert recent[-4] in report(env.thread)[0]


@pytest.mark.parametrize("channel", monitor.CHANNELS)
@pytest.mark.parametrize("size", [1000, 10000])
def test_pack_between_steps(tmp_path, monkeypatch, channel, size):
    env = monitor._home(tmp_path, channel, "workspace")
    monitor._old_pairs(env, size)
    monitor._activate(env)
    # 和打包分页测试同口径，只按条数切片，避免忙机只搬走第一件。
    monkeypatch.setattr(task_record_pack, "_TASK_RECORD_PACK_PAGE_MS", 60_000)
    now = time.time() + monitor.GRACE + 60
    step = task_record_pack.pack_task_records_slice(env.home, {}, now=now)
    ids = tuple(Path(name).stem for name in step["cursor"]["queue"] if name.endswith(".json"))[:PAGE_SIZE]

    def window():
        return env.store.tasks.context_report(env.thread, recent_limit=0, required_task_ids=ids)

    with step_looks.one_step():
        before = window()
    assert len(before[0]) >= len(ids) and not before[1] and not before[2]
    step = task_record_pack.pack_task_records_slice(env.home, step, now=now)
    missing = [key for key in ids if not env.store.storage.task_path(key).exists()]
    assert len(missing) == step["packed"] == task_record_pack._TASK_RECORD_PACK_PAGE_RECORDS
    queries, latest = [], task_record_pack._latest_revisions

    def select(db, scope, stream, relatives):
        queries.append(len(relatives))
        return latest(db, scope, stream, relatives)

    monkeypatch.setattr(task_record_pack, "_latest_revisions", select)
    with step_looks.one_step():
        assert window() == window() == before
    print(channel, size, queries)
    assert queries == [len(missing)]
