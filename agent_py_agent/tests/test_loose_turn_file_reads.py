"""Small context-bundle reads must not import the segment store before a real loose-file miss."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import (
    TurnFileSource,
    context_bundle_artifacts,
    turn_file_mtime_ns,
)

_COLD_LOOSE_READ = """
import gc, json, sys, tracemalloc
from pathlib import Path
from agent_py_agent.agent.user_space import context_bundle_artifacts as artifacts
assert Path(artifacts.__file__).resolve().is_relative_to(Path.cwd().resolve())
p = Path(sys.argv[1])
packer = 'agent_py_agent.agent.user_space.turn_file_pack'
before = packer in sys.modules
gc.collect()
tracemalloc.start()
report = artifacts._read_bundle_report(p)
marks = {"tool_index_marks": {}}
artifacts._tool_index_window(p, marks)
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
print(json.dumps([before, packer in sys.modules, peak, report.payload, marks["tool_index_since_ns"]]))
"""


def test_small_loose_bundle_no_packer_and_bounded_cold_allocation(tmp_path):
    path = tmp_path / "bundle.json"
    path.write_bytes(b'{"artifact_refs":{"items":[]}}')
    root = Path(__file__).resolve().parents[2]
    # Cold module state must be independent of pytest ordering; this child only reads one local JSON.
    child = subprocess.run([sys.executable, "-B", "-c", _COLD_LOOSE_READ, str(path)], cwd=root,
                           capture_output=True, text=True, check=True, timeout=30)
    before, loaded, peak, payload, stamp = json.loads(child.stdout)
    assert payload == {"artifact_refs": {"items": []}} and stamp == path.stat().st_mtime_ns
    assert not before and not loaded, (before, loaded, peak)
    assert peak < 3 * 1024 * 1024


def test_absent_loose_and_packed_files_remain_missing(tmp_path):
    path = tmp_path / "absent.json"
    source = TurnFileSource(path)
    assert not source.exists()
    for read in (source.read_bytes, lambda: turn_file_mtime_ns(path)):
        with pytest.raises(FileNotFoundError) as error:
            read()
        assert error.value.filename == str(path)


def test_legacy_packed_reader_value_supplies_original_bytes_and_timestamp(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import turn_file_pack as pack

    path = tmp_path / "bundle.json"
    original = b'{ "legacy_field": "\\u65e7" }\n'
    stored = pack.TurnFile(path, original, 1234567890123456789, 0o600, True)
    reads = []

    def found(targets):
        assert tuple(targets) == (path,)
        reads.append(path)
        return {path: stored}

    monkeypatch.setattr(pack, "read_packed_turn_files", found)
    source = TurnFileSource(path)
    assert source.read_bytes() == original and source.exists()
    assert turn_file_mtime_ns(path) == stored.mtime_ns
    assert context_bundle_artifacts._read_bundle_report(path).payload == {"legacy_field": "旧"}
    marks = {"tool_index_marks": {}}
    context_bundle_artifacts._tool_index_window(path, marks)
    assert marks["tool_index_since_ns"] == stored.mtime_ns
    assert reads == [path] * 5
    # A loose copy, regardless of its age, remains authoritative over that packed return value.
    path.write_bytes(b'{"loose":true}')
    assert source.read_bytes() == b'{"loose":true}' and source.exists()
    assert turn_file_mtime_ns(path) == path.stat().st_mtime_ns
    assert context_bundle_artifacts._read_bundle_report(path).payload == {"loose": True}
    assert reads == [path] * 5


def test_non_missing_io_failures_are_not_changed_into_absence(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import turn_file_pack as pack

    paths = []
    failure = OSError("synthetic packed read error")

    def fail(target):
        paths.append(target)
        raise failure

    monkeypatch.setattr(pack, "read_packed_turn_file", fail)
    # An ordinary directory is not a missing JSON file. Do not consult a packed copy.
    with pytest.raises(OSError) as native:
        tmp_path.read_bytes()
    assert not isinstance(native.value, FileNotFoundError)
    with pytest.raises(type(native.value)) as forwarded:
        TurnFileSource(tmp_path).read_bytes()
    assert forwarded.value.errno == native.value.errno and not paths
    path = tmp_path / "missing.json"
    source = TurnFileSource(path)
    with pytest.raises(OSError) as unknown:
        source.exists()  # 打包件读不了：直接报错，不当成缺失也不猜成存在。
    assert unknown.value is failure
    for read in (source.read_bytes, lambda: turn_file_mtime_ns(path)):
        with pytest.raises(OSError) as error:
            read()
        assert error.value is failure
    assert paths == [path, path, path]
