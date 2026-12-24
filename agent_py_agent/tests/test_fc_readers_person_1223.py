"""同一户的正常读取：旧文件与只存库的行显示相同，不重复读取账本大小。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import session_list_index, store_index, store_io
from agent_py_agent.agent.memory_archive import compact
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("session_id", ["", "alpha"])
def test_compact_token_summary_uses_bytes_already_read(tmp_path: Path, session_id: str) -> None:
    owner = tmp_path / "owners/local/member"
    directory = owner / "memory_archive/tokens"
    directory.mkdir(parents=True)
    sizes = {}
    for name, total in (("alpha", 15), ("beta", 26)):
        body = json.dumps(
            {"session_id": name, "turn_count": 1, "cumulative_tokens": total, "note": "合成用量"},
            ensure_ascii=False, indent=2,
        ).replace("\n", "\r\n").encode()
        (directory / f"{name}.json").write_bytes(body)
        sizes[name] = len(body)
    options = compact.MemoryCompactPlanOptions(session_id=session_id)
    with kept_files.writable_process_scope(False):
        before = compact.build_memory_compact_plan(owner, options)["tokens"]
    assert kept_files.active_dir(directory) is not None
    assert all(not (directory / f"{name}.json").exists() for name in sizes)
    with patch.object(kept_files, "stat", wraps=kept_files.stat) as size_lookups:
        after = compact.build_memory_compact_plan(owner, options)["tokens"]

    selected = ["alpha"] if session_id else ["alpha", "beta"]
    assert before == after
    assert after["ledger_count"] == after["turn_count"] == len(selected)
    assert after["cumulative_tokens"] == (15 if session_id else 41)
    assert after["total_bytes"] == sum(sizes[name] for name in selected)
    assert {row["session_id"]: row["size_bytes"] for row in after["latest"]} == {
        name: sizes[name] for name in selected
    }
    assert size_lookups.call_count == 0


def test_thread_display_reads_same_record_after_switch(tmp_path: Path) -> None:
    owner = tmp_path / "owners/local/member"
    path = owner / "conversations/threads/topic.json"
    path.parent.mkdir(parents=True)
    payload = {"thread_id": "topic", "title": "展示"}
    body = json.dumps(payload, ensure_ascii=False).encode()
    path.write_bytes(body)
    with kept_files.writable_process_scope(False):
        file_report = store_io.read_json_object_report(path, context="conversation.thread")
        assert session_list_index._source_exists(path)
        assert session_list_index._source_size(path) == len(body)
        file_stamp = session_list_index._stamp(path)
    assert kept_files.active_ref(path) is not None
    assert not path.exists()
    assert store_io.read_json_object_report(path, context="conversation.thread") == file_report == (payload, None)
    assert session_list_index._source_exists(path)
    assert session_list_index._source_size(path) == len(body)
    assert file_stamp != "missing" and session_list_index._stamp(path).startswith("kept:")
    info = kept_files.stat_file(path)
    assert store_index._file_fingerprint(path) == (info.revision, len(body), info.st_mtime_ns, info.revision)
