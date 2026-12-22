"""自由线程构建的每次循环回收都要停下所有线程，耗时随堆增长；回收的频率由新增容器对象数决定。

每次请求都走的路径如果留下互相引用的对象，引用计数放不掉它们，只能等下一次全停顿。这里锁定三处：
- 展示归档写页：json.dump 走纯 Python 流式编码器，每写一页留下一组互相引用的闭包；
- 请求估算：有一条超长正文时，整个请求每次都重走流式编码器；
- HTTP 车道：完成的 Future 仍留着回调，回调若持有票据，就和票据里的 Future 连成环。
"""
from __future__ import annotations

import gc
import io
import json
import weakref
from types import FunctionType

import pytest

from agent_py_agent.agent.conversation.display_archive import (
    archive_display_rows,
    display_archive_dir,
)
from agent_py_agent.agent.gateway_parts import http_lanes
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.tests.test_archive_tokens import _legacy_token_estimate
from agent_py_agent.tests.test_display_archive import _owner
from agent_py_agent.tests.test_s1w1_http_lanes import (  # noqa: F401 - 真实车道服务夹具
    eventually,
    request,
    response,
    server,
)


# 函数用途: 运行一段代码，返回它留下的、只有循环回收才能释放的编码器闭包。
def _encoder_closures_left_by(action) -> list:
    gc.collect()
    gc.set_debug(gc.DEBUG_SAVEALL)
    try:
        action()
        gc.collect()
        return [item for item in gc.garbage if type(item) is FunctionType and item.__module__ == "json.encoder"]
    finally:
        gc.set_debug(0)
        gc.garbage.clear()


def test_display_pages_are_freed_by_reference_counting_and_keep_their_bytes(tmp_path):
    agent, thread = _owner(tmp_path)
    rows = [{"kind": "add", "text": "中🙂\t\"引号\"\\" * 300}, {"kind": "text", "text": ""}]
    references = []
    left = _encoder_closures_left_by(
        lambda: references.extend(archive_display_rows(agent, thread_id=thread.thread_id, rows=rows) for _ in range(5)))
    assert left == []

    directory = display_archive_dir(agent.conversation_store.storage.root / "display_archives", references[0]["archive_id"])
    for name in ("0.json", "manifest.json"):
        written = (directory / name).read_text(encoding="utf-8")
        previous = io.StringIO()
        json.dump(json.loads(written), previous, ensure_ascii=False, separators=(",", ":"))
        assert written == previous.getvalue(), "旧版写出的字节与现在相同，旧版照常读"


@pytest.mark.parametrize("message", [
    {"role": "tool", "content": "行\t\"x\"\\🪴\x01" * 30_000},
    "单条超长正文\n" * 60_000,
])
def test_repeated_estimates_of_a_long_message_do_not_stream_the_whole_request_again(message):
    history = [{"role": "user", "content": f"第 {index} 问"} for index in range(50)]
    payload = {"system_instruction": "系统提示", "messages": [*history, message], "tools": [{"name": "read_file"}]}
    expected = _legacy_token_estimate(payload)
    assert tokens.estimate_tokens(payload) == expected
    estimates = []
    left = _encoder_closures_left_by(lambda: estimates.extend(tokens.estimate_tokens(payload) for _ in range(10)))
    assert estimates == [expected] * 10
    assert left == []


def test_a_long_value_outside_the_history_is_measured_in_pieces():
    payload = {"messages": [{"role": "user", "content": "问"}], "prompt": "提示\u2028\"正文\"\n" * 40_000}
    estimates = []
    left = _encoder_closures_left_by(lambda: estimates.append(tokens.estimate_tokens(payload)))
    assert estimates == [_legacy_token_estimate(payload)]
    assert left == []


def test_a_finished_http_ticket_is_freed_without_the_collector(server, monkeypatch):  # noqa: F811 - 夹具同名
    created = []

    class RecordedTicket(http_lanes._LaneTicket):
        def __init__(self, *args):
            super().__init__(*args)
            created.append(weakref.ref(self))

    monkeypatch.setattr(http_lanes, "_LaneTicket", RecordedTicket)
    gc.disable()
    try:
        for _ in range(3):
            with request(server) as client:
                assert b"200 OK" in response(client)

        # 自由线程构建里跨线程归零的对象由创建它的选择器线程合并，再来一个请求让它走到检查点。
        def freed():
            with request(server) as client:
                response(client)
            return all(ref() is None for ref in created[:3])

        eventually(freed, timeout=5)
    finally:
        gc.enable()
