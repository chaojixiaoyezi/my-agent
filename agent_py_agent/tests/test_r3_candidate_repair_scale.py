"""旧候选账本经真实业务读口报修，再由既有 Gateway 修复车道续作。"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.memory_store import candidate_ledger, candidate_page_index, candidates
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_memory_candidate_daily_v2 import _user_observation
from agent_py_agent.tests.test_r2_store_candidate_paging import _rows
from agent_py_agent.tests.test_v13_w0_harness import v13_call, v13_native  # noqa: F401

_ROW_COUNT = 20_480
_MINIMUM_BYTES = 125_376_820
_SLICE_ENTRIES = 512


def _owner_and_dispatcher(server, agent, user, *, maintenance_enabled=False):
    owner = ensure_owner_home(agent.home_paths.root, OwnerIdentity.provider_user("feishu", user))
    home = home_paths_with_owner(agent.home_paths, owner)
    policy = MemoryRetentionPolicy(
        legal_hold=True, maintenance_enabled=maintenance_enabled, maintenance_interval_seconds=0,
    )
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    agent.config.owner_maintenance_scan_interval_seconds = 0
    maintenance = gateway_loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    assert maintenance.interval == 0
    agent.config.retention_scan_slice_entries = _SLICE_ENTRIES
    agent.config.retention_scan_slice_bytes = 100 * 1024 * 1024
    agent.config.retention_scan_slice_ms = 5_000
    return home, _dispatcher(server, agent)


def _dispatcher(server, agent):
    # HTTP 与派发器独立，直接驱动车道以便逐片检查真实持久检查点。
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = server.paths
    dispatcher.bootstrap_agent = agent
    return dispatcher


def _scale_rows(start, stop):
    observations = [
        replace(
            _user_observation(message_id=f"f03-message-{position}"),
            content="验" * 1_800 + str(position),
            subject_key=f"f03.subject.{position}",
        )
        for position in range(start, stop)
    ]
    return [
        candidates._new_candidate(observation, identifier, key)
        for observation, identifier, key in candidates._prepare_observations(observations)
    ]


def _native_source(path, monkeypatch):
    service = candidates.CandidateService(path)
    with monkeypatch.context() as old:
        old.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
        for start in range(0, _ROW_COUNT, 1024):
            batch = _scale_rows(start, min(start + 1024, _ROW_COUNT))
            with service._locked_candidates():
                rows = service._load_unlocked()
                if not start:
                    rows = candidate_ledger.CandidateRows(path, {"root": None, "count": 0})
                for row in batch:
                    rows.append(row)
                candidates._write_candidates_unlocked(path, rows, admission=candidates._NullAdmission())
    manifest = candidate_ledger.read_manifest(path)
    assert manifest["count"] == _ROW_COUNT
    assert _progress(path) == 0

    # 已经存在的正文回收责任在 legal hold 期间必须继续保存在规范头。
    writer = candidate_ledger.PlannedIndex(path)
    retired = writer.save_row(candidates._new_candidate(*candidates._prepare_observations([
        _user_observation(message_id="f03-held-retired-message")
    ])[0]))
    directory = candidate_ledger.candidate_records_directory(path)
    (directory / retired["ref"]).write_bytes(writer.staged[retired["ref"]])
    path.write_text(candidate_ledger.manifest_text(manifest["root"], manifest["count"], [retired["ref"]]),
                    encoding="utf-8")
    return retired["ref"]


def _progress(path):
    manifest = candidate_ledger.read_manifest(path)
    return candidate_page_index.page_index_progress(candidate_ledger.CandidateRows(path, manifest))


def _body_snapshot(path):
    directory = candidate_ledger.candidate_records_directory(path)
    body_bytes = 0
    snapshot = {}
    for body in directory.glob("*.row"):
        raw = body.read_bytes()
        snapshot[body.name] = (hashlib.sha256(raw).digest(), body.stat().st_mtime_ns)
        body_bytes += len(raw)
    return snapshot, body_bytes


def _read(server, user):
    # 默认混合入口仍须经过 HTTP 凭据、owner 和业务域本身的授权检查。
    return v13_call(server, "learning.candidates.list", {"limit": 50}, user=user)


def _assert_warming(response):
    status, body = response
    assert status == 503, body
    assert body["error"]["code"] == "HOST_NOT_READY", body
    details = {field["key"]: field["value"] for field in body["error"]["details"]}
    assert details["reason"] == "CANDIDATE_INDEX_WARMING", body


def _demand_owners(home):
    path = home.root / "cache" / "candidate_index_repair.sqlite3"
    with private_projection_connection(path, read_only=True) as database:
        return [row[0] for row in database.execute("SELECT owner_id FROM demand ORDER BY ticket")]


# 每个 ABI 自建真实 v2 不可变账本，写盘时间随宿主 I/O 争用变化。
@pytest.mark.slow
@pytest.mark.timeout(600)
def test_old_v2_scale_repairs_after_dispatcher_restart_without_new_reads(v13_native, monkeypatch):  # noqa: F811
    server, agent = v13_native
    user = "r3-f03-native-scale"
    home, dispatcher = _owner_and_dispatcher(server, agent, user)
    path = Path(home.owner_memory_candidates_jsonl)
    retired = _native_source(path, monkeypatch)
    before = _body_snapshot(path)
    assert len(before[0]) == _ROW_COUNT + 1 and before[1] >= _MINIMUM_BYTES
    assert not owner_maintenance._retention_maintenance_due(home.owner_home_dir)

    body_reads = []
    read_body = candidate_ledger._read_candidate_row

    def track_read(index, reference, **kwargs):
        if index.root == path.parent:
            body_reads.append(reference["ref"])
        return read_body(index, reference, **kwargs)

    def reject_full_read(*_args, **_kwargs):
        pytest.fail("候选索引修复不得加载完整规范账本")

    monkeypatch.setattr(candidate_ledger, "_read_candidate_row", track_read)
    monkeypatch.setattr(candidates, "_parse_candidate_ledger", reject_full_read)

    start_readers = Barrier(80)

    def read_together():
        start_readers.wait(timeout=20)
        return _read(server, user)

    with ThreadPoolExecutor(max_workers=80) as pool:
        readers = [pool.submit(read_together) for _ in range(80)]
        for reader in readers:
            _assert_warming(reader.result(timeout=45))
    assert _progress(path) == 0 and body_reads == []
    assert _demand_owners(home) == [home.owner_id]

    dispatcher._history_repair_lane_step()
    progress = _progress(path)
    assert progress == _SLICE_ENTRIES
    assert len(body_reads) == progress
    assert _demand_owners(home) == [home.owner_id]

    # 丢弃发出首片的车道对象。新车道只依赖已有持久报修，完成前禁止任何新读请求。
    del dispatcher
    restarted = _dispatcher(server, agent)
    for _ in range(_ROW_COUNT // _SLICE_ENTRIES + 10):
        if progress == _ROW_COUNT:
            break
        body_reads.clear()
        restarted._history_repair_lane_step()
        next_progress = _progress(path)
        assert 0 < next_progress - progress <= _SLICE_ENTRIES
        assert len(body_reads) == next_progress - progress
        progress = next_progress
    assert progress == _ROW_COUNT
    assert _demand_owners(home) == []

    body_reads.clear()
    status, body = _read(server, user)
    assert status == 200 and body["state"] == "completed", body
    assert len(body["data"]["items"]) == 50 and body["data"]["next_cursor"]
    assert len(body_reads) == 51
    assert candidate_ledger.read_manifest(path)["cleanup"] == [retired]
    assert _body_snapshot(path) == before


def test_legacy_repair_keeps_held_jsonl_bytes(v13_native):  # noqa: F811
    server, agent = v13_native
    user = "r3-f03-legacy"
    home, dispatcher = _owner_and_dispatcher(server, agent, user, maintenance_enabled=True)
    assert not owner_maintenance._retention_maintenance_due(home.owner_home_dir)
    path = Path(home.owner_memory_candidates_jsonl)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = _rows(_SLICE_ENTRIES + 7)
    source = "".join(json.dumps(row.to_record()) + "\n" for row in rows).encode()
    path.write_bytes(source)
    source_mtime = path.stat().st_mtime_ns

    _assert_warming(_read(server, user))
    dispatcher._history_repair_lane_step()
    with pytest.raises(candidates.CandidateIndexUnavailableError, match="正在准备"):
        candidates.CandidateService(path).readonly_page(limit=1)
    restarted = _dispatcher(server, agent)
    restarted._history_repair_lane_step()
    status, response = _read(server, user)
    assert status == 200 and response["state"] == "completed", response
    assert len(response["data"]["items"]) == 50 and response["data"]["next_cursor"]
    assert path.read_bytes() == source and path.stat().st_mtime_ns == source_mtime
