"""B2 sched §C: lossless dated archive slices of data/scheduler/history.jsonl and the store.json preimage."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler import history_archive
from agent_py_agent.agent.scheduler.history_archive import (
    advance_scheduler_archive_slice,
    store_preimage_record,
)
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_OCT, _NOV = 1_790_000_000.0, 1_793_000_000.0  # 2026-09/10 与 2026-11 的时间戳


def _source(owner: Path) -> Path:
    return owner / "data" / "scheduler" / "history.jsonl"


def _write(owner: Path, rows, mode="a") -> None:
    path = _source(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as handle:
        for row in rows:
            handle.write(row if isinstance(row, str) else json.dumps(row, ensure_ascii=False) + "\n")


def _slice(owner: Path, state: dict, *, rows=1000, yields=lambda: False) -> dict:
    return advance_scheduler_archive_slice(owner, state=state, max_rows=rows, max_bytes=1 << 30,
                                           deadline=time.monotonic() + 60, should_yield=yields)


def _commit(state: dict, result: dict) -> dict:
    assert result["error"] is None
    return {**state, "source_generation": result["source_generation"], "snapshot_end": result["snapshot_end"],
            "source_highwater": result["source_highwater"],
            "domain_state": result["domain_state"],
            "sealed_segments": [*state.get("sealed_segments", []), *result["new_segments"]]}


def _archived(owner: Path, segments) -> list:
    payloads = []
    for segment in segments:
        data = (owner / segment["relative_path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == segment["sha256"] and len(data) == segment["bytes"]
        assert segment["period"] in Path(segment["relative_path"]).parts
        lines = [json.loads(line) for line in data.splitlines()]
        assert len(lines) == segment["rows"]
        payloads += [(line["source_offset"], line["payload"]) for line in lines]
    return payloads


def _records(owner: Path) -> list:
    raw, offset, out = _source(owner).read_bytes(), 0, []
    for line in raw.splitlines(keepends=True):
        if line.strip():
            try:
                out.append((offset, json.loads(line)))
            except ValueError:
                out.append((offset, line.decode("utf-8").rstrip("\r\n")))
        offset += len(line)
    return out


def test_resumable_slices_archive_losslessly_into_monthly_segments(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": f"srun_{i}", "status": "done", "ended_at": _OCT + i, "note": "é"} for i in range(5)])
    _write(owner, ["\n", "not json\n"])
    _write(owner, [{"run_id": f"srun_n{i}", "status": "failed", "ended_at": _NOV + i} for i in range(4)])
    state, calls = {}, 0
    while True:
        result = _slice(owner, state, rows=3)
        state, calls = _commit(state, result), calls + 1
        if result["complete"]:
            break
        assert calls < 20 and result["rows"] == 3
    assert calls >= 3 and state["source_highwater"] == _source(owner).stat().st_size
    assert _archived(owner, state["sealed_segments"]) == _records(owner)
    periods = {segment["period"] for segment in state["sealed_segments"]}
    assert periods == {datetime_period(_OCT), datetime_period(_NOV)}
    assert all(segment["relative_path"].startswith("data/scheduler/archive/") for segment in state["sealed_segments"])


def datetime_period(value: float) -> str:
    from datetime import UTC, datetime
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m")


def test_yield_stops_before_work_and_keeps_highwater(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}])
    result = _slice(owner, {}, yields=lambda: True)
    assert result["yielded"] and not result["complete"] and result["new_segments"] == []
    assert result["source_highwater"] == 0 and result["rows"] == 0


def test_catch_up_after_append_keeps_generation_and_only_archives_new_lines(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}])
    state = _commit({}, _slice(owner, {}))
    end = state["source_highwater"]
    _write(owner, [{"run_id": "srun_b", "ended_at": _NOV}])
    result = _slice(owner, state)
    assert result["source_generation"] == state["source_generation"] and result["complete"]
    assert result["snapshot_end"] > end and [s["first_offset"] for s in result["new_segments"]] == [end]
    assert _archived(owner, [*state["sealed_segments"], *result["new_segments"]]) == _records(owner)


@pytest.mark.parametrize("cold_period", [None, "week"])
@pytest.mark.parametrize("append", [False, True])
def test_device_reassignment_preserves_scheduler_archive_cursor(tmp_path, cold_period, append):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}, {"run_id": "srun_b", "ended_at": _OCT}])
    initial = {"cold_segment_period": cold_period}
    state = _commit(initial, _slice(owner, initial, rows=1))
    stamp = state["domain_state"]["source_stamp"]
    stamp[0] += 1  # 模拟上次挂载的设备号，当前路径和文件仍由真实 no-follow FD 校验。
    if append:
        _write(owner, [{"run_id": "srun_c", "ended_at": _OCT}])
    result = _slice(owner, state)
    assert result["error"] is None and result["complete"]
    assert result["source_generation"] == state["source_generation"]
    assert result["domain_state"]["source_stamp"][0] == _source(owner).stat().st_dev
    [new] = result["new_segments"]
    [old] = state["sealed_segments"]
    assert new["first_offset"] == state["source_highwater"]
    assert Path(new["relative_path"]).name.split("-")[1] == Path(old["relative_path"]).name.split("-")[1]
    if cold_period is None:
        assert _archived(owner, [old, new]) == _records(owner)
    else:
        assert b"".join((owner / item["relative_path"]).read_bytes() for item in [old, new]) == _source(owner).read_bytes()


@pytest.mark.parametrize("cold_period", [None, "week"])
def test_device_reassignment_without_prior_prefix_proof(tmp_path, cold_period):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}])
    initial = {"cold_segment_period": cold_period}
    state = _commit(initial, _slice(owner, initial))
    generation = state["source_generation"]
    old_dev, identity_tail = generation.split(":", 1)
    state["source_generation"] = f"{int(old_dev) + 1}:{identity_tail}"
    state.pop("domain_state")
    _write(owner, [{"run_id": "srun_b", "ended_at": _OCT}])
    result = _slice(owner, state)
    [old] = state["sealed_segments"]
    expected_paths = {old["relative_path"]}
    if cold_period is None:
        assert result["error"] is None and result["complete"]
        assert result["source_generation"] != state["source_generation"]
        assert result["source_highwater"] == _source(owner).stat().st_size
        assert [segment["first_offset"] for segment in result["new_segments"]] == [0]
        assert _archived(owner, result["new_segments"]) == _records(owner)
        expected_paths.update(segment["relative_path"] for segment in result["new_segments"])
    else:
        assert result["error"]["code"] == "SCHEDULER_ARCHIVE_SOURCE_CHANGED"
        assert result["source_generation"] == state["source_generation"]
        assert result["source_highwater"] == state["source_highwater"]
        assert result["new_segments"] == []
    paths = {path.relative_to(owner).as_posix() for path in (owner / "data/scheduler/archive").rglob("*.jsonl")}
    assert paths == expected_paths
    assert hashlib.sha256((owner / old["relative_path"]).read_bytes()).hexdigest() == old["sha256"]


@pytest.mark.parametrize("cold_period", [None, "week"])
def test_device_reassignment_with_legacy_scheduler_archive_evidence(tmp_path, cold_period):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}])
    initial = {"cold_segment_period": cold_period}
    state = _commit(initial, _slice(owner, initial))
    old_dev, identity_tail = state["source_generation"].split(":", 1)
    state["source_generation"] = f"{int(old_dev) + 1}:{identity_tail}"
    del state["domain_state"]["source_stamp"]
    del state["domain_state"]["proof_watermark"]
    if cold_period is None:
        del state["domain_state"]["source_boundary"]
    else:
        _write(owner, [{"run_id": "srun_b", "ended_at": _OCT}])
    result = _slice(owner, state)
    assert result["error"] is None and result["complete"]
    assert result["source_highwater"] == _source(owner).stat().st_size
    offsets = [segment["first_offset"] for segment in result["new_segments"]]
    if cold_period is None:
        assert result["source_generation"] != state["source_generation"]
        assert offsets == [0]
        assert _archived(owner, result["new_segments"]) == _records(owner)
        assert _archived(owner, state["sealed_segments"]) == _records(owner)
    else:
        assert result["source_generation"] == state["source_generation"]
        assert offsets == [state["source_highwater"]]


@pytest.mark.parametrize(
    "identity",
    [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "scheduler-archive")],
    ids=["local-main", "feishu-scoped"],
)
@pytest.mark.parametrize("evidence", ["legacy", "verified", "conflicting"])
@pytest.mark.parametrize("append", [False, True], ids=["unchanged", "appended"])
def test_noncold_scheduler_archive_remount(tmp_path, monkeypatch, identity, evidence, append):
    owner = resolve_owner_home(tmp_path, identity).home_dir
    _write(owner, [{"run_id": "first", "ended_at": _OCT}])
    source = _source(owner)
    info = source.stat()
    old_device = info.st_dev + 1
    source_identity = history_archive._source_identity

    def old_source_identity(handle):
        base, observed = source_identity(handle)
        return f"{old_device}:{base.split(':', 1)[1]}", SimpleNamespace(
            st_dev=old_device, st_ino=observed.st_ino, st_size=observed.st_size,
            st_mtime_ns=observed.st_mtime_ns, st_ctime_ns=observed.st_ctime_ns,
        )

    with monkeypatch.context() as old_mount:
        old_mount.setattr(history_archive, "_source_identity", old_source_identity)
        state = _commit({}, _slice(owner, {}))
    [sealed] = state["sealed_segments"]
    if evidence == "legacy":
        state.pop("domain_state")
    else:
        boundary = hashlib.sha256(source.read_bytes()).hexdigest()
        state["domain_state"] = {
            "source_boundary": boundary if evidence == "verified" else "0" * 64,
            "source_stamp": [old_device, source.parent.stat().st_ino, info.st_size, info.st_mtime_ns],
        }
    if append:
        _write(owner, [{"run_id": "second", "ended_at": _OCT}])

    result = _slice(owner, state)
    if evidence == "conflicting":
        assert result["error"]["code"] == "SCHEDULER_ARCHIVE_SOURCE_CHANGED"
        assert result["source_generation"] == state["source_generation"]
        assert result["source_highwater"] == state["source_highwater"]
        assert not result["new_segments"]
        assert set((owner / sealed["relative_path"]).parent.glob("*.jsonl")) == {owner / sealed["relative_path"]}
    else:
        assert result["error"] is None and result["complete"]
        assert result["source_highwater"] == source.stat().st_size
        segments = result["new_segments"]
        if evidence == "legacy":
            assert result["source_generation"] != state["source_generation"]
            assert [segment["first_offset"] for segment in segments] == [0]
            assert sealed["relative_path"] not in {segment["relative_path"] for segment in segments}
            assert _archived(owner, segments) == _records(owner)
        else:
            assert result["source_generation"] == state["source_generation"]
            assert [segment["first_offset"] for segment in segments] == ([info.st_size] if append else [])
            assert _archived(owner, [sealed, *segments]) == _records(owner)
            assert result["domain_state"]["source_stamp"][0] == info.st_dev
    assert hashlib.sha256((owner / sealed["relative_path"]).read_bytes()).hexdigest() == sealed["sha256"]


@pytest.mark.parametrize(
    "identity",
    [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "scheduler-archive")],
    ids=["local-main", "feishu-scoped"],
)
@pytest.mark.parametrize("cold_period", [None, "week"], ids=["monthly", "cold"])
@pytest.mark.parametrize("proof", ["old-watermark", "legacy-stamp", "current-conflict"])
def test_scheduler_remount_with_prior_watermark_proof(tmp_path, identity, cold_period, proof):
    from agent_py_agent.agent.user_space.storage_migration import _merge_progress

    owner = resolve_owner_home(tmp_path, identity).home_dir
    _write(owner, ({"run_id": f"srun_{i}", "ended_at": _OCT} for i in range(1200)))
    initial = {"cold_segment_period": cold_period}
    state = _commit(initial, _slice(owner, initial, rows=1200))
    boundary_key = "source_boundary" if cold_period is None else "raw_source_boundary"
    first_watermark = state["source_highwater"]
    assert state["domain_state"]["proof_watermark"] == first_watermark

    _write(owner, ({"run_id": f"recent_{i}", "ended_at": _OCT} for i in range(1200)))
    advanced = _slice(owner, state, rows=1200)
    assert advanced["error"] is None and advanced["complete"]
    assert advanced["domain_state"][boundary_key] != state["domain_state"][boundary_key]

    # 模拟只带本片进度的回执，编排器发布新续点并继承旧 domain_state。
    newer_proof = advanced.pop("domain_state")
    progress = _merge_progress(state, advanced)
    state.update(progress)
    state["sealed_segments"].extend(advanced["new_segments"])
    assert state["source_highwater"] > first_watermark
    if proof == "legacy-stamp":
        del state["domain_state"]["proof_watermark"]
    elif proof == "current-conflict":
        state["domain_state"] = {**newer_proof, boundary_key: state["domain_state"][boundary_key]}
    state["domain_state"]["source_stamp"][0] += 1

    result = _slice(owner, state, rows=2400)
    for old in state["sealed_segments"]:
        assert hashlib.sha256((owner / old["relative_path"]).read_bytes()).hexdigest() == old["sha256"]
    if proof == "current-conflict":
        assert result["error"]["code"] == "SCHEDULER_ARCHIVE_SOURCE_CHANGED"
        assert result["source_generation"] == state["source_generation"]
        assert result["source_highwater"] == state["source_highwater"]
        assert result["new_segments"] == []
    else:
        assert result["error"] is None and result["complete"]
        assert result["source_generation"] != state["source_generation"]
        assert result["source_highwater"] == state["source_highwater"]
        assert result["domain_state"]["proof_watermark"] == result["source_highwater"]
        assert [segment["first_offset"] for segment in result["new_segments"]] == [0]
        if cold_period is None:
            assert _archived(owner, result["new_segments"]) == _records(owner)
        else:
            [segment] = result["new_segments"]
            assert (owner / segment["relative_path"]).read_bytes() == _source(owner).read_bytes()


def test_source_generation_changes_on_replacement_and_in_place_truncation(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _OCT}, {"run_id": "srun_b", "ended_at": _OCT}])
    state = _commit({}, _slice(owner, {}))
    replacement = _source(owner).with_name("history.jsonl.new")
    replacement.write_text("".join(json.dumps({"run_id": rid, "ended_at": _NOV}) + "\n" for rid in ("srun_z", "srun_y")),
                           encoding="utf-8")
    os.replace(replacement, _source(owner))
    replaced = _slice(owner, state)
    assert replaced["source_generation"] != state["source_generation"]
    assert replaced["new_segments"][0]["first_offset"] == 0 and replaced["complete"]
    state = _commit(state, replaced)
    content = _source(owner).read_bytes()
    with _source(owner).open("r+b") as handle:  # 同inode、首行不变、原地截短：高水位边界失效
        handle.truncate(len(content) - 3)
    truncated = _slice(owner, state)
    assert truncated["source_generation"] != state["source_generation"]
    assert truncated["source_generation"].rsplit(":", 1)[0] == state["source_generation"].rsplit(":", 1)[0]
    assert [segment["first_offset"] for segment in truncated["new_segments"]] == [0]
    assert truncated["source_highwater"] == content.index(b"\n") + 1 and not truncated["complete"]


def test_replaced_source_of_same_length_keeps_both_generations_segments(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _NOV}, {"run_id": "srun_b", "ended_at": _NOV}])
    first = _commit({}, _slice(owner, {}))
    content = _source(owner).read_bytes()
    replacement = _source(owner).with_name("history.jsonl.new")
    replacement.write_bytes(content.replace(b"srun_a", b"srun_z").replace(b"srun_b", b"srun_y"))
    assert replacement.stat().st_size == len(content)
    os.replace(replacement, _source(owner))
    second = _slice(owner, first)
    assert second["source_generation"] != first["source_generation"]
    assert [segment["first_offset"] for segment in second["new_segments"]] == [0]
    state = _commit(first, second)
    paths = [segment["relative_path"] for segment in state["sealed_segments"]]
    assert len(set(paths)) == 2  # 同期同偏移区间，两代段名不同
    for segment in state["sealed_segments"]:  # 旧代封存段未被新代覆盖
        assert hashlib.sha256((owner / segment["relative_path"]).read_bytes()).hexdigest() == segment["sha256"]


def test_existing_segment_is_reused_when_identical_and_never_replaced_when_different(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_a", "ended_at": _NOV}])
    sealed = _slice(owner, {})
    again = _slice(owner, {})  # 未提交状态的重跑落到同一路径同一字节：复用
    assert again["error"] is None and again["new_segments"] == sealed["new_segments"]
    path = owner / sealed["new_segments"][0]["relative_path"]
    path.write_bytes(b"foreign bytes\n")
    conflict = _slice(owner, {})
    assert conflict["error"]["code"] == "SCHEDULER_ARCHIVE_SEGMENT_CONFLICT"
    assert conflict["new_segments"] == [] and path.read_bytes() == b"foreign bytes\n"


def test_store_preimage_is_byte_exact_and_written_once(tmp_path):
    owner = tmp_path / "owner"
    root = owner / "data" / "scheduler"
    repo = SchedulerRepository(root, owner_provider="feishu", owner_kind="user", owner_id="b2-pre",
                               default_timezone="UTC")
    job, _created = repo.create_job(SchedulerJobCreateRequest(
        name="p", prompt="x", thread_id="thread-p", source_task_id="task-p",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
        skill_refs=[], source_request_id="req:p", now=900.0))
    store = root / "store.json"
    legacy_bytes = json.dumps(json.loads(store.read_bytes()), ensure_ascii=False, indent=1).encode()  # 旧版格式
    store.write_bytes(legacy_bytes)
    (root / "store.preimage.json").unlink(missing_ok=True)
    upgraded = SchedulerRepository(root, owner_provider="feishu", owner_kind="user", owner_id="b2-pre",
                                   default_timezone="UTC")
    upgraded.update_job(str(job["job_id"]), patch={"name": "renamed"}, expected_version=job["version"], now=950.0)
    assert store.read_bytes() != legacy_bytes
    first = store_preimage_record(owner)
    assert first["relative_path"] == "data/scheduler/store.preimage.json"
    assert (owner / first["relative_path"]).read_bytes() == legacy_bytes
    assert first["sha256"] == hashlib.sha256(legacy_bytes).hexdigest() and first["schema"]
    current = upgraded.get_job(str(job["job_id"]))
    upgraded.update_job(str(job["job_id"]), patch={"name": "again"}, expected_version=current["version"], now=960.0)
    assert store_preimage_record(owner) == first


def test_cold_scheduler_archive_preserves_exact_bytes_and_resumes(tmp_path):
    from agent_py_agent.agent.contracts.storage_lane_budget import cold_segment_bucket
    from agent_py_agent.agent.user_space.storage_migration import verify_segment

    owner = tmp_path / "owner"
    source = _source(owner)
    source.parent.mkdir(parents=True)
    rows = [
        json.dumps({"run_id": "srun_a", "ended_at": _OCT}).encode() + b"\r\n",
        b"\n",
        b"invalid utf-8 \xff\n",
        json.dumps({"run_id": "srun_b", "ended_at": _NOV}).encode() + b"\n",
    ]
    source.write_bytes(b"".join(rows[:3]))
    state = {"cold_segment_period": "week"}
    receipts = []
    for expected_row in rows[:3]:
        result = _slice(owner, state, rows=1)
        [segment] = result["new_segments"]
        assert (owner / segment["relative_path"]).read_bytes() == expected_row
        assert verify_segment(owner, segment)["sha256"] == hashlib.sha256(expected_row).hexdigest()
        receipts.append(segment)
        state.update(source_generation=result["source_generation"], snapshot_end=result["snapshot_end"],
                     source_highwater=result["source_highwater"], domain_state=result["domain_state"])
    with source.open("ab") as handle:
        handle.write(rows[3])
    result = _slice(owner, state)
    [segment] = result["new_segments"]
    receipts.append(segment)
    assert result["source_generation"] == state["source_generation"]
    assert result["complete"] and result["source_highwater"] == len(b"".join(rows))
    assert segment["period"] == cold_segment_bucket("week", _NOV).split("-", 1)[1]
    assert "/archive/raw/week/" in segment["relative_path"]
    assert b"".join((owner / item["relative_path"]).read_bytes() for item in receipts) == source.read_bytes()


def test_cold_scheduler_archive_rejects_record_larger_than_byte_budget(tmp_path):
    owner = tmp_path / "owner"
    _write(owner, [{"run_id": "srun_long", "ended_at": _OCT, "note": "a" * 250}])
    original = _source(owner).read_bytes()
    for cap, budget in ((0, 128), (128, 1024)):
        result = advance_scheduler_archive_slice(
            owner, state={"cold_segment_period": "day", "cold_segment_max_bytes": cap},
            max_rows=50, max_bytes=budget, deadline=time.monotonic() + 10, should_yield=lambda: False,
        )
        assert result["error"]["code"] == "SCHEDULER_ARCHIVE_RECORD_TOO_LARGE"
        assert result["source_highwater"] == 0 and not result["new_segments"]
    assert _source(owner).read_bytes() == original
