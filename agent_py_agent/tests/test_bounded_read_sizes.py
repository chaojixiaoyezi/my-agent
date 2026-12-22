"""读小文件只申请文件那么大的缓冲：按上限申请会让每个线程不断另拿 32 MB 内存段，网关内存随时间上涨。"""
from __future__ import annotations

import io
import os

import pytest

from agent_py_agent.agent.capability import skills
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.bounded_read import read_at_most


class _Recording(io.BytesIO):
    def __init__(self, body, grow=b""):
        super().__init__(body)
        self.asked, self.grow = [], grow

    def read(self, size=-1):
        self.asked.append(size)
        piece = super().read(size)
        if self.grow:  # 取大小之后、第一次读完之前，别的写者又追加了内容。
            at = self.tell()
            self.seek(0, os.SEEK_END)
            self.write(self.grow)
            self.seek(at)
            piece, self.grow = piece + super().read(size - len(piece)), b""
        return piece


@pytest.mark.parametrize("start", [0, 3, 700, 900])
@pytest.mark.parametrize("limit", [0, 1, 699, 700, 701, 4 << 20])
def test_same_bytes_as_a_plain_bounded_read_with_a_small_buffer(start, limit):
    body = bytes(range(256)) * 2 + b"x" * 188
    stream, plain = _Recording(body), io.BytesIO(body)
    stream.seek(start)
    plain.seek(start)
    assert read_at_most(stream, limit) == plain.read(limit)
    assert stream.tell() == plain.tell()
    assert all(size <= len(body) + 1 for size in stream.asked)


@pytest.mark.parametrize("limit", [900, 5000, 1 << 20])
def test_a_file_that_grows_during_the_read_is_read_to_its_end_or_the_limit(limit):
    stream = _Recording(b"a" * 700, grow=b"b" * 9000)
    assert read_at_most(stream, limit) == (b"a" * 700 + b"b" * 9000)[:limit]


@pytest.mark.parametrize("size", [0, 300, 4095, 4096, 200_000, (1 << 20) + 5])
@pytest.mark.parametrize("bounded", [False, True])
def test_managed_reads_ask_for_the_file_size_not_for_a_megabyte(tmp_path, monkeypatch, size, bounded):
    body = os.urandom(size)
    (tmp_path / "leaf.json").write_bytes(body)
    asked, real = [], os.read

    def recording(descriptor, count):
        asked.append(count)
        return real(descriptor, count)

    monkeypatch.setattr(nofollow_fs.os, "read", recording)
    limit = size if bounded else None
    assert nofollow_fs.read_bytes_beneath(tmp_path, ("leaf.json",), max_bytes=limit) == body
    assert max(asked) <= min(max(size + 1, 4096), 1 << 20)
    if size:
        with pytest.raises(nofollow_fs.ManagedFileReadLimitExceeded):
            nofollow_fs.read_bytes_beneath(tmp_path, ("leaf.json",), max_bytes=size - 1)


def test_reading_a_skill_does_not_reserve_the_four_megabyte_limit(tmp_path, monkeypatch):
    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: x\n---\n正文\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(skills, "read_at_most", lambda stream, limit: seen.append(limit) or read_at_most(stream, limit))
    assert skills.read_skill_text(path).endswith("正文\n")
    assert seen == [skills.MAX_SKILL_BYTES + 1]
