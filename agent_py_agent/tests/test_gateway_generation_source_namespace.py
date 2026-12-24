"""验证真实 Gateway 请求原件和增量块在原子写入期间可读。"""
import json
import os
import threading
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.common import json_io, nofollow_fs
from agent_py_agent.agent.gateway_parts.paths import (
    claimed_request_chunk_path,
    gateway_paths_from_root,
)
from agent_py_agent.agent.gateway_parts.stream_writer import write_chunk_event


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir(mode=0o700)
    return gateway_paths_from_root(root)


@contextmanager
def writing(action, entered, resume):
    errors = []

    def run():
        try:
            action()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run, name='namespace-writer')
    worker.start()
    try:
        assert entered.wait(5), 'original writer did not reach controlled stage'
        yield
    finally:
        resume.set()
        worker.join(5)
        assert not worker.is_alive()
        if errors:
            raise errors[0]


def test_multiline_chunk_producer_appends_separate_json_records(paths):
    paths.processing.mkdir(parents=True)
    chunk = claimed_request_chunk_path(paths.processing / 'legacy.request-1.json', 'legacy.request-1')
    write_chunk_event(chunk, {'kind': 'first', 'text': '合成一'})
    write_chunk_event(chunk, {'kind': 'second', 'text': '合成二'})
    assert [json.loads(line)["text"] for line in chunk.read_bytes().splitlines()] == ["合成一", "合成二"]


def test_original_uuid_writer_zero_byte_stage_keeps_old_canonical_raw(paths, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    paths.processing.mkdir(parents=True)
    path = paths.processing / 'legacy.request-1.json'
    old = b'{"id":"legacy.request-1","status":"pending"}'
    path.write_bytes(old)
    entered, resume = threading.Event(), threading.Event()
    original = json_io.serialize_private_json_no_newline

    def pause(payload, **kwargs):
        entered.set()
        assert resume.wait(5)
        return original(payload, **kwargs)

    monkeypatch.setattr(json_io, 'serialize_private_json_no_newline', pause)
    with kept_files.writable_process_scope(False):
        with writing(lambda: json_io.write_private_json_file_atomic_no_newline_unlocked(
                path, {'id': 'legacy.request-1', 'status': 'pending', 'updated': True}), entered, resume):
            stages = list(path.parent.glob('.*.tmp'))
            assert len(stages) == 1 and stages[0].stat().st_size == 0
            assert path.read_bytes() == old
        assert json.loads(path.read_bytes())["updated"] is True


@pytest.mark.parametrize("portable", [False, True])
def test_atomic_binary_writer_hides_unpublished_request_bytes(paths, monkeypatch, portable):
    parts = ('requests', 'processing', 'job.json')
    path = paths.root.joinpath(*parts)
    path.parent.mkdir(parents=True)
    old = b'{"status":"pending"}'
    updated = b'{"status":"processing"}'
    path.write_bytes(old)
    entered, resume = threading.Event(), threading.Event()
    original = os.write

    def partial(fd, content):
        if threading.current_thread().name == 'namespace-writer' and not entered.is_set():
            written = original(fd, content[:1])
            entered.set()
            assert resume.wait(5)
            return written
        return original(fd, content)

    if portable:
        monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    if nofollow_fs._supports_dir_fd():
        staged = updated[:1]
        monkeypatch.setattr(nofollow_fs.os, 'write', partial)
    else:
        staged = updated
        original_sync = os.fsync

        def after_write(fd):
            if threading.current_thread().name == 'namespace-writer':
                entered.set()
                assert resume.wait(5)
            original_sync(fd)

        monkeypatch.setattr(nofollow_fs.os, 'fsync', after_write)
    with writing(lambda: nofollow_fs.write_bytes_atomic_beneath(
            paths.root, parts, updated), entered, resume):
        stages = list(path.parent.glob('.*.tmp-*'))
        assert len(stages) == 1 and stages[0].read_bytes() == staged
        assert path.read_bytes() == old
    assert path.read_bytes() == updated
