"""普通引用文件的字节数：缺项可为零；读失败不能冒充空文件。"""
from __future__ import annotations

import errno
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.memory_archive.compact_context_bundle import (
    main_context_bundle_source_refs,
)


def _row(path, **metadata):
    return main_context_bundle_source_refs({"ref": str(path), **metadata})[0]


@pytest.mark.parametrize("data", [b"", b"three"])
def test_regular_file_keeps_its_size_and_existing_diagnostic(tmp_path, monkeypatch, data):
    path = tmp_path / "source.json"
    path.write_bytes(data)

    def unexpected(_):
        pytest.fail("an existing regular source does not need a second lookup")

    monkeypatch.setattr(user_space, "read_packed_turn_file", unexpected)
    diagnostic = {"category": "data_parse"}
    row = _row(path, load_error=diagnostic)
    assert row["size_bytes"] == len(data)
    assert row["load_error"] == diagnostic


@pytest.mark.parametrize("fallback", [None, b"", b"alternate"])
def test_only_a_missing_primary_file_uses_optional_source(tmp_path, monkeypatch, fallback):
    path = tmp_path / "not-present.json"
    seen = []

    def lookup(ref):
        seen.append(ref)
        return None if fallback is None else SimpleNamespace(data=fallback)

    monkeypatch.setattr(user_space, "read_packed_turn_file", lookup)
    assert _row(path)["size_bytes"] == (len(fallback) if fallback is not None else 0)
    assert seen == [path]


def test_invalid_parent_is_reported_instead_of_zero_bytes(tmp_path, monkeypatch):
    parent = tmp_path / "plain-file"
    parent.write_bytes(b"kept")
    path = parent / "source.json"

    def unexpected(_):
        pytest.fail("a primary stat failure is not a missing primary file")

    monkeypatch.setattr(user_space, "read_packed_turn_file", unexpected)
    with pytest.raises(NotADirectoryError) as raised:
        _row(path)
    assert raised.value.filename == str(path)
    assert parent.read_bytes() == b"kept"


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOENT])
def test_secondary_read_keeps_the_actual_io_error(tmp_path, monkeypatch, code):
    path = tmp_path / "not-present.json"
    error = OSError(code, "secondary read failed", str(tmp_path / "reader-input"))

    def lookup(ref):
        assert ref == path
        raise error

    monkeypatch.setattr(user_space, "read_packed_turn_file", lookup)
    with pytest.raises(OSError) as raised:
        _row(path)
    assert raised.value is error
