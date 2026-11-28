"""父目录与版本锁的真实 FD 遇到关闭错误时保留普通错误优先级。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_py_agent.agent.capability import persona_storage_io as storage


# LLM: 只观测原严格打开得到的FD，门和实际close仍原实现；不构造来源或借错误码授信。
# 函数用途: 保留两个原上下文的确切FD，供关一次和不抢primary断言。
def enter_context(root, kind, monkeypatch):
    targets = []
    directory = storage.open_directory_beneath
    opened = storage._openat_file

    def directories(*args, **kwargs):
        descriptor = directory(*args, **kwargs)
        targets.append(descriptor)
        return descriptor

    def files(*args, **kwargs):
        descriptor = opened(*args, **kwargs)
        targets.append(descriptor)
        return descriptor

    monkeypatch.setattr(storage, "open_directory_beneath", directories)
    monkeypatch.setattr(storage, "_openat_file", files)
    context = (
        storage.parent_directory(root / "anchor", create=True)
        if kind == "parent"
        else storage.versions_lock(root / "versions.jsonl")
    )
    context.__enter__()
    return context, targets


# LLM: 每个目标先真实close再报次生OSError，只观测原FD；没有retry、重开或补偿写。
# 函数用途: 证明资源确实归还，而且每个FD恰好关闭一次。
def secondary_closes(targets, monkeypatch):
    close = os.close
    counts = {}
    errors = []

    def closing(descriptor):
        close(descriptor)
        if descriptor in targets:
            counts[descriptor] = counts.get(descriptor, 0) + 1
            error = OSError("secondary original FD close")
            errors.append(error)
            raise error

    monkeypatch.setattr(os, "close", closing)
    return counts, errors



@pytest.mark.parametrize("kind", ["parent", "versions"])
@pytest.mark.parametrize(
    "primary", [None, OSError("ordinary body failure"), ValueError("ordinary conflict")]
)
def test_default_and_ordinary_close_errors_keep_original_priority(
    tmp_path, monkeypatch, kind, primary
):
    context, targets = enter_context(tmp_path, kind, monkeypatch)
    counts, errors = secondary_closes(targets, monkeypatch)
    with pytest.raises(OSError) as caught:
        context.__exit__(type(primary) if primary else None, primary, None)
    assert caught.value is errors[-1]
    assert counts == dict.fromkeys(targets, 1)
