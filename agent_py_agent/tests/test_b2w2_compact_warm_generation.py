# LLM: 真实 ConversationStore 追加（登记代次）与真实选择入口；只旁观 _prefix_hasher/_position_line 计数，不替换校验结果。
# 模块用途: 回归 W1 暖读有界：已登记纯追加只续验新尾，原地改写/外进程追加/截断/替换/粗时间窗内的未知改动一律完整重哈希。
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_py_agent
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import ConversationStore, transcript_generation
from agent_py_agent.agent.conversation import message_selection as selection
from agent_py_agent.agent.runtime_errors import DataCorruptionError


# LLM: 进程级位置缓存与代次链换成测试私有字典，不关闭缓存、不改容量或信任窗口。
# 函数用途: 隔离同进程其他测试留下的缓存与代次链。
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(selection, "_POSITION_CACHE", OrderedDict())
    monkeypatch.setattr(transcript_generation, "_RUNS", OrderedDict())


# 函数用途: 建一个真实存储线程并经真实追加入口写入若干行。
def _thread(tmp_path, rows=40):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner", "now": 1.0}).thread_id
    _append(store, thread_id, rows)
    return store, thread_id


# 函数用途: 经 MessageStore.append 追加交替角色的行（真实写锁与代次登记）。
def _append(store, thread_id, rows, start=0):
    for number in range(start, start + rows):
        store.messages.append({"thread_id": thread_id, "role": "user" if number % 2 == 0 else "assistant",
                               "content": f"row {number} " + "历史" * 64, "now": 1.0 + number})


# LLM: 只累计真实函数的入参规模后原样转交；hash结果与解析结果不变。
# 函数用途: 统计完整前缀重哈希字节与位置索引解析行数。
def _spy(monkeypatch):
    work = SimpleNamespace(prefix_bytes=0, prefix_calls=0, parsed_rows=0)
    real_prefix, real_line = selection._prefix_hasher, selection._position_line

    # 函数用途: 记录一次完整前缀重哈希的字节数后转交真实实现。
    def prefix(handle, through):
        work.prefix_bytes += through
        work.prefix_calls += 1
        return real_prefix(handle, through)

    # 函数用途: 记录一次逐行解析后转交真实实现。
    def line(path, raw, *args):
        work.parsed_rows += 1
        return real_line(path, raw, *args)
    monkeypatch.setattr(selection, "_prefix_hasher", prefix)
    monkeypatch.setattr(selection, "_position_line", line)
    return work


# 函数用途: 以选择器走真实 select_message_snapshot，返回有序地址。
def _select(store, thread_id, **options):
    snapshot = selection.select_message_snapshot(
        store.messages, thread_id, selector_factory=lambda _positions: lambda row: row.role == "user", **options)
    return snapshot, tuple(snapshot.addresses)


# 函数用途: 丢弃全部进程内缓存与代次后做一次完整选择，作为同字节来源的对照结果。
def _fresh_select(store, thread_id, monkeypatch):
    monkeypatch.setattr(selection, "_POSITION_CACHE", OrderedDict())
    monkeypatch.setattr(transcript_generation, "_RUNS", OrderedDict())
    return _select(store, thread_id)[1]


# 函数用途: 计算热文件当前大小。
def _size(store, thread_id):
    return store.storage.message_path(thread_id).stat().st_size


# LLM: 计数上界只随新增字节/行增长：冷读之后暖读与追加后暖读完整前缀重哈希为0，只解析新行；选择结果与无缓存完整选择逐址一致。
# 函数用途: 锁定已登记纯追加的暖读不再重哈希历史前缀。
def test_warm_and_appended_loads_hash_no_prefix_and_parse_only_new_rows(tmp_path, monkeypatch):
    store, thread_id = _thread(tmp_path)
    work = _spy(monkeypatch)
    cold = _select(store, thread_id)[1]
    assert work.parsed_rows == 40 and work.prefix_bytes == 0
    work.parsed_rows = 0
    warm = _select(store, thread_id)[1]
    assert (work.prefix_bytes, work.parsed_rows) == (0, 0) and warm == cold
    _append(store, thread_id, 2, start=40)
    appended = _select(store, thread_id)[1]
    assert (work.prefix_bytes, work.parsed_rows) == (0, 2)
    again = _select(store, thread_id, interrupt_check=lambda: False)[1]
    assert (work.prefix_bytes, work.parsed_rows) == (0, 2) and again == appended
    assert appended == _fresh_select(store, thread_id, monkeypatch) and len(appended) == 21


# LLM: 同长度单字节原地改写并用 os.utime 复原 mtime：ctime 必变，代次接不上链，必须完整重哈希并按新字节重建。
# 函数用途: 防止只凭大小/mtime 复用被改写的缓存前缀。
def test_in_place_byte_flip_with_restored_mtime_forces_full_rehash(tmp_path, monkeypatch):
    store, thread_id = _thread(tmp_path)
    path = store.storage.message_path(thread_id)
    _select(store, thread_id)
    work = _spy(monkeypatch)
    stamp = path.stat()
    raw = path.read_bytes()
    offset = raw.index(b"row 2 ")
    with path.open("r+b") as handle:
        handle.seek(offset + 4)
        handle.write(b"8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (stamp.st_size, stamp.st_mtime_ns)
    snapshot, addresses = _select(store, thread_id)
    assert work.prefix_bytes >= len(raw) and work.parsed_rows == 40
    changed = next(address for address in addresses if address.offset <= offset < address.offset + address.length)
    assert changed.digest == hashlib.sha256(path.read_bytes()[changed.offset:changed.offset + changed.length]).digest()
    assert [row.content for row in snapshot].count("row 8 " + "历史" * 64) == 2


# LLM: racily-clean：本进程未登记、ctime 仍在 cache_freshness 窗口内的改动不签发锚点，未变 stat 的下一次照旧完整重哈希；
#   窗口过去（以窗口常量为0模拟）后完整校验一次即签发锚点，此后暖读不再重哈希。
# 函数用途: 锁定粗时间戳文件系统下的完整重哈希条件与其后的有界暖读。
def test_unpublished_change_inside_trust_window_is_rehashed_until_settled(tmp_path, monkeypatch):
    store, thread_id = _thread(tmp_path)
    path = store.storage.message_path(thread_id)
    path.write_bytes(path.read_bytes())  # 外部写者：同字节原地重写，未经登记
    _select(store, thread_id)
    work = _spy(monkeypatch)
    _select(store, thread_id)
    assert work.prefix_calls == 3 and work.prefix_bytes == 3 * path.stat().st_size
    monkeypatch.setattr(cache_freshness, "CACHE_TRUST_AGE_SECONDS", 0.0)
    _select(store, thread_id)
    work.prefix_bytes = work.prefix_calls = 0
    _select(store, thread_id)
    assert (work.prefix_calls, work.prefix_bytes) == (0, 0)


# LLM: 另一进程经同一写锁追加不会在本进程登记：本进程锚点接不上当前代次，必须完整核对已缓存前缀后再续新行。
# 函数用途: 锁定外进程写者回到完整验证。
def test_foreign_process_append_forces_full_prefix_verification(tmp_path, monkeypatch):
    store, thread_id = _thread(tmp_path)
    _select(store, thread_id)
    before = _size(store, thread_id)
    code = ("import sys\nfrom agent_py_agent.agent.conversation import ConversationStore\n"
            "ConversationStore(sys.argv[1]).messages.append({'thread_id': sys.argv[2], 'role': 'user', "
            "'content': 'foreign row', 'now': 99.0})\n")
    env = {**os.environ, "PYTHONPATH": str(Path(agent_py_agent.__file__).resolve().parent.parent)}
    subprocess.run([sys.executable, "-c", code, str(tmp_path / "conversations"), thread_id],
                   check=True, cwd=tmp_path, env=env, timeout=60)
    work = _spy(monkeypatch)
    snapshot, addresses = _select(store, thread_id)
    assert work.prefix_bytes >= before and work.parsed_rows == 1
    assert [row.content for row in snapshot][-1] == "foreign row"
    assert addresses == _fresh_select(store, thread_id, monkeypatch)


# LLM: 截断与同字节换inode都打断代次链；截断后经登记追加也只从新链起步，期间每次都回到完整核对/重建。
# 函数用途: 锁定截断、替换后的完整路径与结果一致性。
@pytest.mark.parametrize("mutation", ["truncate", "replace"])
def test_truncation_and_replacement_force_the_full_path(tmp_path, monkeypatch, mutation):
    store, thread_id = _thread(tmp_path)
    path = store.storage.message_path(thread_id)
    _select(store, thread_id)
    raw = path.read_bytes()
    if mutation == "truncate":
        with path.open("r+b") as handle:
            handle.truncate(raw.rindex(b"\n", 0, len(raw) - 1) + 1)
    else:
        other = path.with_name(path.name + ".new")
        other.write_bytes(raw)
        os.chmod(other, 0o600)
        other.replace(path)
    work = _spy(monkeypatch)
    addresses = _select(store, thread_id)[1]
    assert work.parsed_rows == (39 if mutation == "truncate" else 40)
    assert addresses == _fresh_select(store, thread_id, monkeypatch)
    _append(store, thread_id, 1, start=40)
    work.prefix_bytes = work.parsed_rows = 0
    _select(store, thread_id)
    assert work.parsed_rows == 1 and work.prefix_bytes >= len(raw) - 4096
    work.prefix_bytes = 0
    _select(store, thread_id)
    assert work.prefix_bytes == 0


# LLM: 可信代次（真实登记追加）下，回调在 factory/predicate/interrupt 阶段做同长改写、截断或换inode，有界复核仍必须失败关闭：
#   未登记改动让代次接不上链，回到完整重哈希；换inode由路径身份核对拒绝。
# 函数用途: 锁定有界选择期复核不放过回调造成的来源改动。
@pytest.mark.parametrize("phase", ["factory", "predicate", "interrupt"])
@pytest.mark.parametrize("mutation", ["rewrite", "truncate", "replace"])
def test_trusted_index_still_fails_closed_on_callback_tampering(tmp_path, monkeypatch, phase, mutation):
    store, thread_id = _thread(tmp_path)
    path = store.storage.message_path(thread_id)
    _select(store, thread_id)
    work = _spy(monkeypatch)
    _select(store, thread_id)
    assert work.prefix_bytes == 0
    original, mutated = path.read_bytes(), []

    # 函数用途: 只在第一次被调用时改动测试来源。
    def mutate():
        if mutated:
            return False
        mutated.append(True)
        if mutation == "replace":
            other = path.with_name(path.name + ".new")
            other.write_bytes(original)
            other.replace(path)
        else:
            path.write_bytes(original[:-1] if mutation == "truncate" else original.replace(b"row 3 ", b"row 9 ", 1))
        return False

    # 函数用途: 在指定回调阶段触发来源改动。
    def factory(_positions):
        if phase == "factory":
            mutate()
        return lambda row: not mutate() if phase == "predicate" else True

    with pytest.raises(DataCorruptionError):
        selection.select_message_snapshot(store.messages, thread_id, selector_factory=factory,
                                          interrupt_check=mutate if phase == "interrupt" else None)
