"""分页会话的终稿只核对被引用的历史成员，删除标记和归属验证继续生效。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.gateway_parts import request_context as context
from agent_py_agent.agent.gateway_parts import request_history as history
from agent_py_agent.tests.test_hist_question import _other_writer
from agent_py_agent.tests.test_tool_turn_workspace import _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_final_message_members(tmp_path, monkeypatch, size, kind):
    env = _question(tmp_path, kind, size)
    storage = env.store.storage
    thread = env.store.threads.require(env.thread)
    last = thread.task_ids[-1]
    root = task_history.history_root(storage.thread_path(env.thread))
    request = SimpleNamespace(agent=env.agent, request={}, request_id=env.task, on_chunk=None)
    turn = context.GatewayConversationContext(thread_id=env.thread)
    messages, seen = [], []
    original = task_history.read_bytes_beneath

    def read(base, parts, **options):
        if base == root and parts[0] == "members":
            seen.append(parts)
        return original(base, parts, **options)

    def final(text):
        seen.clear()
        with step_looks.one_step():
            history.persist_gateway_assistant_result(request, turn, SimpleNamespace(response=text))
        return len(seen)

    monkeypatch.setattr(task_history, "read_bytes_beneath", read)
    monkeypatch.setattr(history, "_append_or_queue_gateway_assistant",
                        lambda _ctx, _turn, fields: messages.append(fields["content"]) is None)
    empty = final("已核对最近的历史记录。")
    named = final("本次选择 " + last)
    record = root.joinpath(*task_history._member_parts(last))
    raw = record.read_bytes()
    _other_writer(record, json.dumps(dict(json.loads(raw), removed=True)).encode())
    removed = final("本次选择 " + last)
    _other_writer(record, raw)
    with step_looks.one_step():
        assert env.store.tasks.context_report(env.thread)[0][-1].task_id == last
        with locked_json_path(storage.thread_path(env.thread)):
            task_history.remove(storage.thread_path(env.thread), thread, last)
        assert last not in {row.task_id for row in env.store.tasks.context_report(env.thread)[0]}
    assert messages == ["已核对最近的历史记录。", "本次选择 当前任务", "本次选择 " + last]
    print(kind, size, "无引用、单条引用、删除后", empty, named, removed)
    assert (empty, named, removed) == (0, 1, 1)
