"""同一归档文件写后回读不重新打开，换名不能当作已经交付。"""
import io
import json
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_archive import storage
from agent_py_agent.agent.prompting_parts import thread_persona


@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/users/u"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_plain_question_handles(tmp_path, monkeypatch, scope, n):
    home = tmp_path / scope
    archive = home / "memory_archive/audit/2026-01-01.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b'{"event_id":"old","value":"unchanged"}\n' * n)
    snapshot = home / "persona/thread_prefix/thread.json"
    snapshot.parent.mkdir(parents=True)
    sections = dict(agents="", soul="", user="x" * n, diagnostics="")
    snapshot.write_text(json.dumps(dict(schema_version=1, epoch={}, sections=sections)))
    calls = []

    def count(func):
        def wrap(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path).name in (archive.name, snapshot.name):
                calls.append((Path(path).name, func.__name__))
            return func(path, *args, **kwargs)
        return wrap

    record = {"event_id": "new", "value": "本次"}
    with monkeypatch.context() as watch:
        for module, name in [(os, "open"), (io, "open"), (os, "lstat")]:
            watch.setattr(module, name, count(getattr(module, name)))
        storage._append_verified_jsonl_records(archive, [record], key="event_id")
        assert thread_persona._read_snapshot_cached(snapshot)["sections"] == sections
    print(scope, n, calls)
    assert calls.count((archive.name, "open")) == 1
    assert calls.count((snapshot.name, "lstat")) <= 2
    with pytest.raises(storage.MemoryArchiveError):
        storage._verify_records_exist(archive, [{**record, "value": "不同"}], key="event_id")
    snapshot.unlink()
    assert thread_persona._read_snapshot_cached(snapshot) is None

    write = os.write

    def move_after_write(fd, content):
        written = write(fd, content)
        if os.path.samestat(os.fstat(fd), archive.stat()):
            archive.rename(archive.with_suffix(".previous"))
            archive.write_text(json.dumps(record) + "\n")
        return written

    monkeypatch.setattr(os, "write", move_after_write)
    with pytest.raises(storage.MemoryArchiveError):
        storage._append_verified_jsonl_records(archive, [record], key="event_id")



@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/groups/g"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_compact_syncs_the_descriptor_it_wrote(tmp_path, monkeypatch, scope, n):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.memory_archive.compact_apply import _append_durable_record_unlocked

    ledger = tmp_path / scope / "memory_archive/compact_applies/ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(b'{"apply_id":"prior"}\n' * n)
    real_open, real_fsync, real_write = os.open, os.fsync, os.write
    opened, synced = [], []

    def record_open(file, *args, **kwargs):
        fd = real_open(file, *args, **kwargs)
        if str(file).endswith(ledger.name):
            opened.append(fd)
        return fd

    io_open = io.open

    def record_stream(file, *args, **kwargs):
        stream = io_open(file, *args, **kwargs)
        if str(file).endswith(ledger.name):
            opened.append(stream.fileno())
        return stream

    def record_sync(fd):
        synced.append(fd)
        real_fsync(fd)

    def replace_on_write(fd, data):
        count = real_write(fd, data)
        ledger.rename(ledger.with_suffix(".previous"))
        ledger.touch()
        return count

    with monkeypatch.context() as watch:
        watch.setattr(os, "open", record_open)
        watch.setattr(io, "open", record_stream)
        watch.setattr(os, "fsync", record_sync)
        end = _append_durable_record_unlocked(ledger, {"apply_id": "first"})
        assert end == ledger.stat().st_size
        print(scope, n, len(opened), len(synced))
        assert len(opened) == 1 and synced == opened
        watch.setattr(os, "write", replace_on_write)
        with pytest.raises(NoFollowPathError):
            _append_durable_record_unlocked(ledger, {"apply_id": "second"})
