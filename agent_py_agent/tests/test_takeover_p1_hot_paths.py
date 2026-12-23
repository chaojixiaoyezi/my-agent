from __future__ import annotations

import codecs
import errno
import os
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.concurrency import lock_order
from agent_py_agent.agent.conversation.compact_reachability import _JsonSnapshot


@pytest.mark.parametrize(
    ("raw", "expected_type"),
    [
        (codecs.BOM_UTF8 + b"{}", "JSONDecodeError"),
        ("{}".encode("utf-16"), "UnicodeDecodeError"),
        ("{}".encode("utf-32"), "UnicodeDecodeError"),
        (b'{"bad":"\xff"}', "UnicodeDecodeError"),
    ],
)
def test_json_byte_reader_preserves_strict_utf8(tmp_path, raw, expected_type):
    target = tmp_path / "record.json"
    target.write_bytes(raw)
    report = json_io.read_json_object_report(target)
    assert report.payload == {}
    assert report.load_error["error_type"] == expected_type


def test_compact_snapshot_uses_original_bytes_after_replacement(tmp_path):
    path = tmp_path / "record.json"
    path.write_bytes(b'{"version":1}')
    snapshot = _JsonSnapshot(path, path.read_bytes())
    path.write_bytes(b'{"version":2}')
    assert json_io.read_json_object_report(snapshot).payload == {"version": 1}


def test_invalid_write_never_leaves_temporary_fd(tmp_path, monkeypatch):
    path = tmp_path / "record.txt"
    path.write_bytes(b"old")
    opened = []
    real_open = os.open

    def track_open(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if flags & os.O_EXCL:
            info = os.fstat(descriptor)
            opened.append((descriptor, info.st_dev, info.st_ino))
        return descriptor

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", track_open)
        with pytest.raises(UnicodeEncodeError):
            json_io.write_private_text_file_atomic_unlocked(path, "\udcff")
    for descriptor, device, inode in opened:
        try:
            current = os.fstat(descriptor)
        except OSError as error:
            assert error.errno == errno.EBADF
        else:
            if (device, inode) == (current.st_dev, current.st_ino):
                os.close(descriptor)
                pytest.fail("临时文件描述符泄漏")
    assert path.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [path]
    json_io.write_private_text_file_atomic_unlocked(path, "a\r\n\udcff", preserve_bytes=True)
    assert path.read_bytes() == b"a\r\n\xff"


@pytest.mark.skipif(os.name == "nt", reason="Windows 测试用户未必能创建目录符号链接")
def test_verified_path_key_revalidation_and_weak_lock_sharing(tmp_path, monkeypatch):
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    holder = json_io.path_thread_lock(first / "record.json")
    assert json_io.path_thread_lock(alias / "record.json") is holder

    original_resolve = Path.resolve
    calls = []

    def counted_resolve(path, *args, **kwargs):
        calls.append(path)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted_resolve)
    assert json_io.path_thread_lock(alias / "record.json") is holder
    assert calls == []
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    replacement = json_io.path_thread_lock(second / "record.json")
    assert json_io.path_thread_lock(alias / "record.json") is replacement
    assert replacement is not holder
    assert calls == []


@pytest.mark.skipif(os.name == "nt", reason="此用例模拟 POSIX unlink 后仍打开的 inode")
def test_descriptor_does_not_certify_replaced_link_or_inode(tmp_path):
    source = tmp_path / "record.lock"
    source.write_bytes(b"")
    with source.open("rb") as reader:
        assert json_io._descriptor_matches_lock_path(reader.fileno(), source)
        first = tmp_path / "retired.lock"
        source.rename(first)
        source.symlink_to(first)
        assert not json_io._descriptor_matches_lock_path(reader.fileno(), source)
        source.unlink()
        source.hardlink_to(first)
        assert not json_io._descriptor_matches_lock_path(reader.fileno(), source)
        source.unlink()
        source.touch()
        assert not json_io._descriptor_matches_lock_path(reader.fileno(), source)
    with source.open("rb") as reader:
        assert json_io._descriptor_matches_lock_path(reader.fileno(), source)


def test_sampled_lock_wait_hold_and_deadline_are_bounded(tmp_path, monkeypatch):
    lock_order.reset_for_tests()
    monkeypatch.setattr(lock_order, "_TIMING_SAMPLE_STRIDE", 1)
    level = lock_order.LockLevel.JSON_PATH
    try:
        with json_io.locked_json_path(tmp_path / "timed.json", category=level):
            pass
        lock = threading.Lock()
        with lock:
            with lock_order.ordered_lock(level, lock, deadline_s=0.0) as acquired:
                assert not acquired
        snapshot = lock_order.lockdep_snapshot()["timing"]
        rows = {row["kind"]: row for row in snapshot["rows"]}
        assert rows["thread"]["wait"]["samples"] == rows["thread"]["hold"]["samples"] == 1
        assert rows["thread"]["failed_wait"]["samples"] == 1
        assert rows["file"]["wait"]["samples"] == rows["file"]["hold"]["samples"] == 1
        assert all(len(row["wait"]["counts"]) == len(snapshot["bucket_upper_ns"]) + 1 for row in rows.values())
        assert "timed.json" not in str(rows)
    finally:
        lock_order.reset_for_tests()
