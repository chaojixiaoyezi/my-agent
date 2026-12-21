"""普通归档读取：真实单户写入/维护，原消费入口和可续读的既有预算。"""
from __future__ import annotations

import errno
import hashlib
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.user_space import owner_state, run_dir_pack
from agent_py_agent.tests.test_fr_export_resumed_run import _write_output
from agent_py_agent.tests.test_fr_monitor_run_pack import NOW, _maintain, _run, _toy_env


@pytest.fixture
def active_owner(tmp_path, monkeypatch):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, "local")
    wiring.finish(ctx)
    return env


def _archive_output(env, number, *, created_at=None):
    task, root = _run(env, number, created_at=created_at)
    content = f"普通同户归档正文 {number}"
    record = _write_output(root, task, task, "report", content)
    request = reader.ReadToolOutputArtifactRequest(
        env.root, record["scoped_call_id"], run_id=task, task_id=task, request_id=task, scope_mode="current_run",
    )
    return root / run_dir_pack._TOOL_INDEX_MEMBER, request, content


def test_packed_index_eio_is_local_and_unknown_is_not_missing(active_owner, monkeypatch, capsys):
    owner = active_owner
    bad, good = sorted(_archive_output(owner, n) for n in (801, 802))
    assert _maintain(owner)["packed_runs"] == 2
    for path, request, content in (bad, good):
        assert not path.exists()
        assert reader.read_tool_output_artifact(request)["content"] == content

    path, bad_req, _ = bad
    relative = path.relative_to(owner.root).as_posix().removesuffix("/" + run_dir_pack._TOOL_INDEX_MEMBER)
    original = OSError(errno.EIO, "ordinary synthetic index read", str(path))
    member = run_dir_pack._Snapshot.member

    def fault_once():
        seen = []

        def read(snapshot, key, name):
            if (key, name) == (relative, run_dir_pack._TOOL_INDEX_MEMBER) and not seen:
                seen.append(key)
                raise original
            return member(snapshot, key, name)

        return read, seen

    good_path, good_req, good_content = good
    read, seen = fault_once()
    with monkeypatch.context() as patch:
        patch.setattr(run_dir_pack._Snapshot, "member", read)
        result = reader.read_tool_output_artifact(good_req)
    with capsys.disabled():
        print(f"UNRELATED_INDEX outcome={result.get('error_code', result['ok'])} fault_count={len(seen)}")
    assert result["ok"] and result["content"] == good_content, result
    assert seen == [relative] and good_path != path

    read, seen = fault_once()
    with monkeypatch.context() as patch:
        patch.setattr(run_dir_pack._Snapshot, "member", read)
        result = reader.read_tool_output_artifact(bad_req)
    assert seen == [relative]
    assert result["error_code"] == "artifact_unreadable"
    assert str(path) in result["message"] and original.strerror in result["message"]
    assert "ENOENT" not in result["message"] and not result["reads_artifact_body"]

    absent = replace(bad_req, artifact_ref=f"{bad_req.run_id}:nonexistent")
    read, seen = fault_once()
    with monkeypatch.context() as patch:
        patch.setattr(run_dir_pack._Snapshot, "member", read)
        result = reader.read_tool_output_artifact(absent)
    assert seen == [relative] and result["error_code"] == "artifact_unreadable"
    assert original.strerror in result["message"]
    assert reader.read_tool_output_artifact(absent)["error_code"] == "artifact_not_registered"

    read, seen = fault_once()
    with monkeypatch.context() as patch:
        patch.setattr(run_dir_pack._Snapshot, "member", read)
        with pytest.raises(OSError) as raised:
            run_dir_pack.read_packed_run_file(path)
    assert raised.value.filename == str(path) and raised.value.__cause__ is original
    with capsys.disabled():
        print(f"MEMBER_EIO target_errno={original.errno} cause_preserved={raised.value.__cause__ is original}")


def test_owner_snapshot_close_fault_is_visible_not_an_absent_index(active_owner, monkeypatch):
    _, request, _ = _archive_output(active_owner, 804)
    assert _maintain(active_owner)["packed_runs"] == 1
    original = owner_state._file_row_snapshot
    broken = OSError(errno.EIO, "ordinary synthetic catalog read")

    @contextmanager
    def fail_close(*args, **kwargs):
        with original(*args, **kwargs) as db:
            yield db
            raise broken

    with monkeypatch.context() as patch:
        patch.setattr(owner_state, "_file_row_snapshot", fail_close)
        result = reader.read_tool_output_artifact(request)
    assert result["error_code"] == "artifact_unreadable" and not result["reads_artifact_body"]
    assert broken.strerror in result["message"] and str(active_owner.root / "runs") in result["message"]
    assert reader.read_tool_output_artifact(request)["ok"]


def test_packed_indexes_use_budget_pages_and_resume_without_rereading_the_prefix(
    active_owner, monkeypatch, capsys,
):
    owner = active_owner
    member = run_dir_pack._Snapshot.member
    initialize = run_dir_pack._Snapshot.__init__
    staged = {}
    member_reads = []
    opened = []
    virtual = 0.0
    elapsed_per_index = 0.005

    def counted(snapshot, relative, name):
        nonlocal virtual
        if name == run_dir_pack._TOOL_INDEX_MEMBER:
            virtual += elapsed_per_index
            member_reads.append(relative)
        return member(snapshot, relative, name)

    def opened_snapshot(snapshot, *args, **kwargs):
        opened.append(True)
        initialize(snapshot, *args, **kwargs)

    seeded = 0
    trials = []
    for step, size in enumerate((32, 128, 512)):
        for seq in range(seeded, size):
            index, request, content = _archive_output(owner, 1000 + seq)
            staged[index] = request, content
        assert _maintain(owner, now=NOW + timedelta(days=step), ticks=192)["packed_runs"] == size - seeded
        seeded = size
        assert all(not index.exists() for index in staged)
        request, content = staged[max(staged)]  # 顺序最后一个才命中；不能用提前碰中取巧。
        budget_count = int(request.index_lookup_timeout_ms / (1000 * elapsed_per_index))
        with monkeypatch.context() as patch:
            clock = SimpleNamespace(monotonic=lambda: virtual)
            patch.setattr(tool_output_paths, "time", clock)
            patch.setattr(reader, "time", clock)
            patch.setattr(run_dir_pack._Snapshot, "member", counted)
            patch.setattr(run_dir_pack._Snapshot, "__init__", opened_snapshot)
            counts, snapshots, offsets, all_read = [], [], [], set()
            for _ in range(1 + size // (budget_count - 1) + 1):
                member_reads.clear()
                opened.clear()
                plan = reader.prepare_tool_output_artifact_read(request)
                counts.append(len(member_reads))
                snapshots.append(len(opened))
                offsets.append(plan.index_state or "done")
                all_read.update(member_reads)
                if plan.record is not None:
                    break
        with capsys.disabled():
            print(f"PACKED_PAGE size={size} budget_ms={request.index_lookup_timeout_ms} "
                  f"members={counts} snapshots={snapshots} states={offsets} distinct={len(all_read)}")
        trials.append((size, budget_count, request, content, plan, counts, snapshots, offsets, all_read))

    for size, budget_count, request, content, plan, counts, snapshots, offsets, all_read in trials:
        assert max(counts) <= budget_count + 1, (size, counts)
        assert plan.record is not None, (size, offsets)
        assert all(value == "lookup_incomplete" for value in offsets[:-1])
        assert snapshots == [1] * len(counts)
        assert len(all_read) == size and sum(counts) <= size + len(counts) - 1
        assert reader.read_tool_output_artifact(request, prepared=plan)["content"] == content


def test_ordinary_pack_publication_restarts_a_changed_history_prefix(active_owner, monkeypatch, capsys):
    owner = active_owner
    created = NOW - timedelta(hours=2)

    def run_key(number):
        return hashlib.sha256(f"srun_{number:032x}".encode()).hexdigest()

    subject, *peers = sorted(range(870, 873), key=run_key)
    for number in peers:
        _archive_output(owner, number, created_at=created.isoformat())
    assert _maintain(owner)["packed_runs"] == len(peers)
    task = f"srun_{subject:032x}"
    request = reader.ReadToolOutputArtifactRequest(
        owner.root, f"{task}:report", run_id=task, task_id=task, request_id=task, scope_mode="current_run",
    )
    member = run_dir_pack._Snapshot.member
    virtual = 0.0
    member_keys = []

    def counted(snapshot, relative, name):
        nonlocal virtual
        if name == run_dir_pack._TOOL_INDEX_MEMBER:
            virtual += 0.28
            member_keys.append(relative)
        return member(snapshot, relative, name)

    def poll():
        with monkeypatch.context() as patch:
            clock = SimpleNamespace(monotonic=lambda: virtual)
            patch.setattr(tool_output_paths, "time", clock)
            patch.setattr(reader, "time", clock)
            patch.setattr(run_dir_pack._Snapshot, "member", counted)
            return reader.read_tool_output_artifact(request)

    assert poll()["index_state"] == "lookup_incomplete"
    assert len(member_keys) == 2 and all(key.endswith(run_key(peers[i])[:24]) for i, key in enumerate(member_keys))
    index, registered, content = _archive_output(owner, subject, created_at=created.isoformat())
    assert registered == request
    # 打包走每日保留轮；下一天才真正触发新一轮，而不是读上轮的页收据。
    assert _maintain(owner, now=NOW + timedelta(days=1))["packed_runs"] == 1
    assert not index.exists()
    continuation = []
    for _ in range(len(peers) + 3):
        result = poll()
        if result["ok"]:
            break
        continuation.append(result["index_state"])
    with capsys.disabled():
        print(f"NEW_PACK_DURING_LOOKUP peers={len(peers)} continuation={continuation} resolved={result['ok']}")
    assert continuation and all(state == "lookup_incomplete" for state in continuation)
    assert result["ok"] and result["content"] == content
