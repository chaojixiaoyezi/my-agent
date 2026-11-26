"""S4-5p：共享目标时钟的根路径解析可证明未变时复用，冷 owner 每次通知读取新建 store 不再逐级 lstat 存储根。

- 冷 owner 的 notices 读取每次都新建 ConversationStore(initialize=False)，构造里 shared_goal_clocks 对存储根做
  resolve(strict=False)（逐级 lstat）：进程内微基准里是每次冷读取 61 次 Python 文件调用中的 19 次。现在绝对根经
  resolve_directory_cached 取同一个规范路径；相对根照原样解析。
"""
from __future__ import annotations

import os
from pathlib import Path

from agent_py_agent.agent.conversation import goal_clock
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.io.verified_read_cache import clear_verified_read_cache


# LLM: 包住 os.path.realpath 记下每次调用，原样委托；Path.resolve 经它逐级解析。
# 函数用途: 统计逐级路径解析的次数。
def _count_realpath(monkeypatch):
    calls = []
    real = os.path.realpath

    # 函数用途: 记一次调用后委托真实解析。
    def counted(path, *args, **kwargs):
        calls.append(os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", counted)
    return calls


# LLM: 同一绝对根第二次构造 store 不再逐级解析；两个 store 仍共用同一个时钟组。
# 函数用途: 锁定绝对根的解析结果被复用。
def test_repeated_store_construction_reuses_the_root_resolution(tmp_path, monkeypatch):
    clear_verified_read_cache()
    root = tmp_path / "conversations"
    first = ConversationStore(root)
    calls = _count_realpath(monkeypatch)
    second = ConversationStore(root, initialize=False)
    third = ConversationStore(root, initialize=False)
    assert first.goal_clock is second.goal_clock is third.goal_clock
    assert str(root) not in calls, "撤修复：每次新建 store 都对存储根逐级 lstat"


# LLM: 经链接父目录的路径与规范路径得到同一个键（与 resolve(strict=False) 同值），共用同一个时钟组。
# 函数用途: 锁定复用不改变共享边界。
def test_a_symlinked_spelling_of_the_root_shares_the_canonical_clock_group(tmp_path):
    clear_verified_read_cache()
    real_parent = tmp_path / "real"
    root = real_parent / "conversations"
    root.mkdir(parents=True)
    alias = tmp_path / "alias"
    os.symlink(real_parent, alias)
    canonical = ConversationStore(root, initialize=False)
    aliased = ConversationStore(alias / "conversations", initialize=False)
    assert (alias / "conversations").resolve(strict=False) == root.resolve(strict=False)
    assert aliased.goal_clock is canonical.goal_clock
    other = ConversationStore(tmp_path / "other", initialize=False)
    assert other.goal_clock is not canonical.goal_clock


# LLM: 相对根照原样 resolve(strict=False)：以“~”开头的相对路径不做家目录展开，不存在的用户名也不报错。
# 函数用途: 锁定相对根的解析与原来完全相同。
def test_relative_roots_keep_the_plain_resolution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = Path("~s45p-no-such-user") / "conversations"
    group = goal_clock.shared_goal_clocks(root)
    assert group is goal_clock.shared_goal_clocks(Path(os.path.realpath(tmp_path)) / root)
