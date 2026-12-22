"""自由线程构建的每次循环回收都要停下所有线程，耗时随堆增长；回收的频率由新增容器对象数决定。

每次请求都走的路径如果留下互相引用的对象，引用计数放不掉它们，只能等下一次全停顿。这里锁定：
- 展示归档写页：json.dump 走纯 Python 流式编码器，每写一页留下一组互相引用的闭包。
"""
from __future__ import annotations

import gc
import io
import json
from types import FunctionType

from agent_py_agent.agent.conversation.display_archive import (
    archive_display_rows,
    display_archive_dir,
)
from agent_py_agent.tests.test_display_archive import _owner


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
