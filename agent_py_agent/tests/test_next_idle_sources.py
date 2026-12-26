"""跨车道复用完整回执，只让有新来源的车道读取正文。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness, step_looks
from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_hist_people import _finish_links, _links
from agent_py_agent.tests.test_hist_quiet import _history
from agent_py_agent.tests.test_s4_5g_idle_floor import _fs_calls

KEPT_VIEW = False
OWNERS = pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/quiet"))


@OWNERS
@pytest.mark.parametrize("count", (1000, 10_000))
def test_retirement_accepts_complete_closed_links(tmp_path, monkeypatch, relative, count, capsys):
    home = tmp_path / "owners" / relative
    folder = _links(home, count)
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10**10,
                            monotonic=time.monotonic)
    for module in (cache_freshness, discovery):
        monkeypatch.setattr(module, "time", clock)
    assert _finish_links(home) is False
    coverage = discovery._closed_links(home, folder, folder.lstat())
    assert coverage and coverage.complete

    def visit():
        read = discovery._RetirementRead(float("inf"), home=home)
        try:
            with step_looks.one_step():
                active = discovery._retirement_links_present(home, folder.parent, read)
                read.verify()
                return active
        except discovery._RetirementSlice:
            return "partial"

    with _fs_calls() as calls:
        result = visit()
    with capsys.disabled():
        print("retirement", relative, count, result, dict(calls), flush=True)
    assert result is False and calls["scandir"] == 0
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert calls.total() <= 9
    # 保留原目录 inode 和原回执，只把上级换成链接。不能沿链接接受先前的终态。
    parent = folder.parent.parent
    displaced = parent.with_name("previous")
    parent.rename(displaced)
    parent.symlink_to(displaced, target_is_directory=True)
    try:
        with step_looks.one_step():
            assert discovery._closed_links(home, folder, folder.lstat()) is None
    finally:
        parent.unlink()
        displaced.rename(parent)
    # 原子替换注销整轮收据。未核到新行或身份损坏均不能判空。
    changed = folder / "srun_00000.json"
    temp = folder / "replacement"
    temp.write_text('{"task_id":"srun_00000","status":"active"}')
    os.replace(temp, changed)
    assert visit() is not False


@OWNERS
@pytest.mark.parametrize("count", (5000, 50_000))
def test_notice_binding_header_only(tmp_path, relative, count, capsys):
    root = tmp_path / "owners" / relative
    root.mkdir(parents=True)
    path = root / "workspace/runtime/workspaces/default/conversations/channel_bindings.json"
    body = json.dumps({f"conversation-{i}": f"thread-{i}" for i in range(count)}).encode()
    try:
        with kept_files.writable_process_scope():
            kept_files.write(path, body, mtime_ns=17)
            with kept_files.transaction(root, scope="user") as db:
                queries = []
                db.set_trace_callback(queries.append)
                try:
                    before = http_handlers._capture_notice_path_stamps((path,))
                finally:
                    db.set_trace_callback(None)
                assert before is not None
                rows = [q for q in queries if "FROM kept_files" in q and "revision" in q]
            with capsys.disabled():
                print("notice", relative, count, "payload-tail", len(rows), flush=True)
            kept_files.write(path, body.replace(b"thread-1", b"thread-x"), mtime_ns=17)
            after = http_handlers._capture_notice_path_stamps((path,), previous=before)
            assert after is not None and after != before
            kept_files.remove(path)
            assert http_handlers._capture_notice_path_stamps((path,), previous=after) != after
            assert not rows
    finally:
        kept_files.close_connections(root)


@OWNERS
@pytest.mark.parametrize("count", (45_000, 450_000))
def test_migration_sparse_buckets(tmp_path, relative, count, capsys):
    home = tmp_path / "owners" / relative
    _history(home, count)
    directory = home.joinpath(*blobs.ROOT)
    directory.mkdir(parents=True)
    with _fs_calls() as calls:
        first = blobs.compact_legacy_tool_result_blobs_slice(home, allow_unlink=False)
    with capsys.disabled():
        print("migration", relative, count, dict(calls), first, flush=True)
    assert first["complete"] and not first["packed"]
    # 首次建索引会改变自身代次，核实新代后，纯空轮只比根目录和索引。
    assert blobs.compact_legacy_tool_result_blobs_slice(home, allow_unlink=False)["complete"]
    with _fs_calls() as quiet:
        assert blobs.compact_legacy_tool_result_blobs_slice(home, allow_unlink=False)["complete"]
    with capsys.disabled():
        print("migration-quiet", relative, count, dict(quiet), flush=True)
    assert quiet.total() <= 5
    _, blob = blobs.externalize_tool_result({"output": "存量工具记录"}, min_chars=1)
    digest = blob.ref.removeprefix("sha256:")
    source = home.joinpath(*blobs.legacy_parts(digest))
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(blob.data)
    moved = blobs.compact_legacy_tool_result_blobs_slice(home, allow_unlink=False)
    assert moved["packed"] == 1 and source.read_bytes() == blobs.read_packed(home, digest)
    assert calls["open"] < 64 and calls["lstat"] < 128
