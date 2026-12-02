# LLM: 真实存储与真实选择入口；冷进程以清空进程内缓存/代次链模拟。只旁观解析/前缀哈希计数，不替换校验结果。
# 模块用途: 回归巨大未压缩线程的持久位置索引：冷进程不逐行解析、追加只续写新行、损坏/过期一律回到原冷解析且结果一致。
from __future__ import annotations

import json
import os
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore, transcript_generation
from agent_py_agent.agent.conversation import message_selection as selection
from agent_py_agent.agent.conversation import transcript_position_index as positions
from agent_py_agent.agent.conversation.message_scan import TRANSCRIPT_ROTATE_BYTES
from agent_py_agent.agent.conversation.models import MessageLogEntry


# 函数用途: 把进程内位置缓存与代次链换成空字典，等价于一个新的冷进程。
def _cold(monkeypatch):
    monkeypatch.setattr(selection, "_POSITION_CACHE", OrderedDict())
    monkeypatch.setattr(transcript_generation, "_RUNS", OrderedDict())


# 函数用途: 每个用例都从空的进程内缓存与代次链开始。
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    _cold(monkeypatch)


# LLM: 按存储原序列化直接写入超过轮转阈值的热文件（巨大未压缩线程形状），之后的追加都走真实 MessageStore.append。
# 函数用途: 准备一个超过 TRANSCRIPT_ROTATE_BYTES 的真实线程。
def _giant(tmp_path, rows=240):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner", "now": 1.0}).thread_id
    path = store.storage.message_path(thread_id)
    with path.open("ab") as handle:
        for number in range(rows):
            entry = MessageLogEntry(message_id=f"msg-{number:05d}", thread_id=thread_id,
                                    role="user" if number % 2 == 0 else "assistant",
                                    content=f"row {number} " + "x" * 4400, created_at=1.0 + number)
            handle.write((json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode())
    assert path.stat().st_size >= TRANSCRIPT_ROTATE_BYTES
    return store, thread_id, path


# 函数用途: 统计位置索引逐行解析行数与完整前缀重哈希字节。
def _spy(monkeypatch):
    work = SimpleNamespace(parsed_rows=0, prefix_bytes=0)
    real_line, real_prefix = selection._position_line, selection._prefix_hasher

    # 函数用途: 记录一次逐行解析后转交真实实现。
    def line(path, raw, *args):
        work.parsed_rows += 1
        return real_line(path, raw, *args)

    # 函数用途: 记录一次完整前缀重哈希的字节数后转交真实实现。
    def prefix(handle, through):
        work.prefix_bytes += through
        return real_prefix(handle, through)
    monkeypatch.setattr(selection, "_position_line", line)
    monkeypatch.setattr(selection, "_prefix_hasher", prefix)
    return work


# 函数用途: 走真实选择入口，返回有序地址。
def _select(store, thread_id):
    return tuple(selection.select_message_snapshot(
        store.messages, thread_id, selector_factory=lambda _positions: lambda row: row.role == "user").addresses)


# 函数用途: 读出持久位置索引的记录行。
def _records(path):
    return (path.parent / positions.positions_name(path)).read_bytes().splitlines(keepends=True)


# LLM: 冷进程只做一次内容级前缀SHA-256、零逐行解析；追加后只多一条新行记录（底记录逐字节不变）；结果与逐行解析逐址一致。
# 函数用途: 锁定持久位置索引的冷启动收益与O(新行)续写。
def test_cold_process_reuses_persisted_positions_without_parsing(tmp_path, monkeypatch):
    store, thread_id, path = _giant(tmp_path)
    parsed = _select(store, thread_id)
    base = _records(path)
    assert len(base) == 1
    _cold(monkeypatch)
    work = _spy(monkeypatch)
    assert _select(store, thread_id) == parsed
    assert work.parsed_rows == 0 and work.prefix_bytes <= 3 * path.stat().st_size
    store.messages.append({"thread_id": thread_id, "role": "user", "content": "tail", "now": 999.0})
    work.parsed_rows = 0
    appended = _select(store, thread_id)
    records = _records(path)
    assert work.parsed_rows == 1 and records[0] == base[0] and len(records) == 2
    assert len(records[1]) < len(base[0]) // 40  # 一条新行记录，与历史行数无关
    _cold(monkeypatch)
    work.parsed_rows = 0
    assert _select(store, thread_id) == appended and work.parsed_rows == 0
    (path.parent / positions.positions_name(path)).unlink()
    _cold(monkeypatch)
    assert _select(store, thread_id) == appended and work.parsed_rows == 241


# LLM: 单比特损坏（封印失配）、重封印的错位偏移（首尾相接失配）、热文件同长原地改写（完整SHA失配）都不得采用持久索引：
#   回到逐行解析，结果与无持久索引的完整解析一致，并整份重写出干净索引供下一冷进程使用。
# 函数用途: 锁定持久位置索引的失败关闭与自愈。
@pytest.mark.parametrize("damage", ["bit_flip", "resealed_offset", "transcript_rewrite"])
def test_damaged_or_stale_persisted_positions_fall_back_to_full_parse(tmp_path, monkeypatch, damage):
    store, thread_id, path = _giant(tmp_path)
    _select(store, thread_id)
    index_path = path.parent / positions.positions_name(path)
    raw = index_path.read_bytes()
    if damage == "bit_flip":
        at = raw.index(b'"rows":[[') + 40
        index_path.write_bytes(raw[:at] + bytes([raw[at] ^ 1]) + raw[at + 1:])
    elif damage == "resealed_offset":
        record = json.loads(raw)
        record["rows"][5][0] += 1
        record["seal"] = positions._seal({key: value for key, value in record.items() if key != "seal"})
        index_path.write_bytes((json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode())
    else:
        content = path.read_bytes()
        at = content.index(b"row 7 ") + 4
        with path.open("r+b") as handle:
            handle.seek(at)
            handle.write(b"9")
    _cold(monkeypatch)
    work = _spy(monkeypatch)
    recovered = _select(store, thread_id)
    assert work.parsed_rows == 240
    index_path.unlink()
    _cold(monkeypatch)
    assert _select(store, thread_id) == recovered
    _cold(monkeypatch)
    work.parsed_rows = 0
    assert _select(store, thread_id) == recovered and work.parsed_rows == 0
    assert os.stat(index_path).st_mode & 0o077 == 0
