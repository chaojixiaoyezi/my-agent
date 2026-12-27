"""同户日维护与续片只报告当天本通道第一次实际失败。"""
import json
import logging
import sys
from collections import Counter
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.memory_store.retention_models import (
    MemoryRetentionAction,
    MemoryRetentionError,
    MemoryRetentionReport,
)
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_repair")])
def home(tmp_path, request, caplog):
    caplog.set_level(logging.WARNING, logger=maintenance.__name__)
    base = ensure_my_agent_home(tmp_path / "home")
    return home_paths_with_owner(base, ensure_owner_home(base.root, request.param))


def _warnings(caplog):
    return [record.getMessage() for record in caplog.records
            if record.name == maintenance.__name__ and record.getMessage().startswith("OWNER_MAINTENANCE_ERROR ")]


def test_daily_isolation_reports_first_real_failure(home, caplog):
    work = home.owner_tasks_dir / "2026-01-01" / "broken" / "work"
    work.mkdir(parents=True)
    path = work / "state.json"
    path.write_text("{broken")
    result = maintenance.run_owner_retention_if_due(home, now=200000)
    assert result.isolated_error_count > 1
    first = result.retention.isolated_errors[0]
    lines = [line for line in _warnings(caplog) if "lane=owner_retention " in line]
    assert len(lines) == 1 and first.error_code in lines[0] and first.message[:30] in lines[0]
    assert path.read_text() == "{broken"


def test_first_failure_by_category_and_isolation_after_marker_reread(home, caplog):
    path = home.owner_data_dir / "maintenance.json"
    first = MemoryRetentionAction("action-private", "cache", "delete", home.owner_cache_dir / "old",
                                  "过期", "failed")
    later = MemoryRetentionAction("second", "cache", "delete", home.owner_cache_dir / "later",
                                  "第二条", "collision")
    changed = MemoryRetentionAction("third", "tmp", "delete", home.owner_tmp_dir / "file",
                                    "源文件已改变", "state_changed")
    isolated = MemoryRetentionError("BROKEN_RECORD", "broken", "记录损坏")
    failure = MemoryRetentionError("MEMORY_RETENTION_ACTION_FAILED", str(first.path),
                                   "PermissionError: 无权删除\r\nBearer abcdef12345 " + "长" * 500)
    retention = MemoryRetentionReport(True, (first, later, changed), (isolated, failure), isolated_errors=(isolated,))
    for now, count in ((200000, 3), (200001, 3), (200000 + DAY_SECONDS, 6)):
        with maintenance.locked_json_path(path):
            previous = json.loads(path.read_text()) if path.exists() else {}
            result = maintenance._write_maintenance_result(path, retention, previous, now, {})
        assert (result.failed_action_count, result.isolated_error_count) == (3, 1)
        assert len(_warnings(caplog)) == count
    lines = _warnings(caplog)
    assert lines[:3] == lines[3:]
    assert any("lane=cache " in line and "PermissionError" in line and "无权删除" in line for line in lines)
    assert any("lane=owner_retention " in line and "BROKEN_RECORD" in line and "记录损坏" in line for line in lines)
    assert any("lane=tmp " in line and "state_changed" in line and "源文件已改变" in line for line in lines)
    assert all(len(line) <= 300 and len(line.splitlines()) == 1 for line in lines)
    assert all(word not in "".join(lines) for word in ("abcdef12345", "第二条", "action-private", home.owner_id))


@pytest.mark.parametrize("preserve", [True, False])
def test_lane_receipt_and_exception_on_continuation(home, caplog, monkeypatch, preserve):
    marker = home.owner_data_dir / "maintenance.json"
    previous = {"maintenance_partial": True, "apply_outcome": "refused" if preserve else "applied",
                "legal_hold": False, "last_attempt_at": 200000, "last_daily_cleanup_at": 200000,
                "storage_maintenance": {"continuation_pending": True,
                                        "retention_deletion_safe": not preserve,
                                        "pending_kinds": ["thread_index"], "next_kind": "thread_index",
                                        "lane_reports": {"previous": {"errors": [{"code": "STALE"}]}}}}
    if preserve:
        previous["storage_maintenance"]["preservation_lanes"] = {"pending_kinds": ["thread_index"]}
    marker.write_text(json.dumps(previous))
    resolve = storage_lanes.resolve_storage_lane
    raised = []

    def lane(request):
        if raised:
            raise OSError("无法打开索引")
        return dict(cursor={}, complete=False, items=1, bytes=0,
                    errors=[{"code": "INDEX_INVALID", "message": "缺少表"},
                            {"code": "INDEX_BUSY", "message": "第二条"}])

    def resolver(kind, *, projection_only=False):
        return lane if kind == "thread_index" else resolve(kind, projection_only=projection_only)

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolver)
    for now in (200001, 200002, 200001 + DAY_SECONDS):
        with maintenance.locked_json_path(marker):
            maintenance._run_quota_continuation_slice(marker, home, json.loads(marker.read_text()), now)
        raised.append(now)
    lines = _warnings(caplog)
    assert len(lines) == 2
    assert all("lane=thread_index " in line for line in lines)
    assert "INDEX_INVALID" in lines[0] and "缺少表" in lines[0] and "第二条" not in lines[0]
    assert "OSError" in lines[1] and "无法打开索引" in lines[1]


def test_daily_effects_use_the_first_error_of_each_source(home, caplog):
    marker = home.owner_data_dir / "maintenance.json"
    effects = {
        "candidate_node_continuation": {"errors": ["CANDIDATE_READ_FAILED", "LATER"]},
        "derived_records_pruned": {"stores": [
            {"executed": True},
            {"error_type": "OSError", "error_message": "无法核实引用", "reason": "error"},
            {"error_type": "PermissionError", "reason_code": "LATER", "reason": "error"},
        ]},
        "local_store_events_maintenance": {"discovery_errors": [
            {"source": "workspace_scan", "error_type": "PermissionError", "path": "workspaces", "errno": 13}]},
        "run_closeout_backfill": {"error_type": "DatabaseError", "reason": "error"},
        "asset_usage": {"error_type": "OSError", "reason": "asset_usage_unavailable"},
        "local_store_fts_upgrade": {"error_type": "DatabaseError", "status": "unknown"},
    }
    with maintenance.locked_json_path(marker):
        maintenance._write_maintenance_result(marker, MemoryRetentionReport(True, ()), {}, 200000, effects)
    assert _warnings(caplog) == [
        "OWNER_MAINTENANCE_ERROR lane=asset_usage error_type=OSError error=asset_usage_unavailable",
        "OWNER_MAINTENANCE_ERROR lane=candidate_node_continuation error_type=CANDIDATE_READ_FAILED error=CANDIDATE_READ_FAILED",
        "OWNER_MAINTENANCE_ERROR lane=derived_records_pruned error_type=OSError error=无法核实引用",
        "OWNER_MAINTENANCE_ERROR lane=local_events error_type=PermissionError error=workspaces",
        "OWNER_MAINTENANCE_ERROR lane=local_store_fts_upgrade error_type=DatabaseError error=unknown",
        "OWNER_MAINTENANCE_ERROR lane=run_closeout_backfill error_type=DatabaseError error=error",
    ]


def test_storage_receipts_keep_original_fields_and_log_only_the_first_error(home, caplog):
    marker = home.owner_data_dir / "maintenance.json"
    errors = {
        "runtime_history": {"code": "LEGACY_BLOB_UNLINK_GRACE_UNAVAILABLE", "error_type": "ValueError",
                            "reason": "无法核实部署配置的旧工具结果删除宽限期"},
        "session_task_payloads": {"code": "PermissionError", "path": "tasks/bad"},
        "task_call_telemetry": {"code": "TELEMETRY_RECORD_SKIPPED", "record_code": "INVALID_JSON"},
        "process_sessions": {"code": "process_session_unreadable"},
    }
    first = {}
    for lane, entry in errors.items():
        receipt = storage_lanes.validate_lane_receipt(
            dict(cursor={}, complete=False, items=2, bytes=0, errors=[entry, {"code": "LATER"}]))
        maintenance._lane_failure(first, lane, receipt["errors"])
    previous = {"schema_version": "owner-maintenance.v1", "maintenance_epoch": 4}
    marker.write_text(json.dumps(previous))
    with maintenance.locked_json_path(marker):
        maintenance._write_maintenance_result(marker, MemoryRetentionReport(True, ()), previous,
                                              200000, {}, first_errors=first)
    assert _warnings(caplog) == [
        "OWNER_MAINTENANCE_ERROR lane=process_sessions error_type=process_session_unreadable error=process_session_unreadable",
        "OWNER_MAINTENANCE_ERROR lane=runtime_history error_type=ValueError error=无法核实部署配置的旧工具结果删除宽限期",
        "OWNER_MAINTENANCE_ERROR lane=session_task_payloads error_type=PermissionError error=tasks/bad",
        "OWNER_MAINTENANCE_ERROR lane=task_call_telemetry error_type=TELEMETRY_RECORD_SKIPPED error=INVALID_JSON",
    ]
    saved = json.loads(marker.read_text())
    assert saved["schema_version"] == previous["schema_version"]
    assert saved["reported_failures"] == {"day": 2, "lanes": sorted(errors)}


def test_daily_logging_300_owners_no_extra_io(tmp_path, caplog):
    """每户从真实的保留回执写出三次，分别核首报、当日续片和次日。"""
    base = ensure_my_agent_home(tmp_path / "home")
    calls = Counter()
    lines = Counter()
    collecting = False

    def count(frame, event, fn):
        nonlocal collecting
        if event in ("call", "return"):
            if frame.f_code in (maintenance._retention_failures.__code__, maintenance._publish_with_failures.__code__):
                collecting = event == "call"
            elif frame.f_code == maintenance._publish_marker.__code__:
                calls["writes"] += event == "call"
                collecting = event == "return"
            elif frame.f_code == maintenance._maintenance_marker.__code__:
                calls["reads"] += event == "call"
        elif event == "c_call" and frame.f_code == logging.StreamHandler.emit.__code__ and fn.__name__ == "write":
            # pytest 的多个日志接收器各抄一份同一行。行数单列，只统计维护自身的额外读写。
            return
        elif collecting and event == "c_call" and fn.__name__ in (
            "open", "stat", "lstat", "scandir", "listdir", "read", "write", "connect",
            "execute", "executemany", "executescript", "commit", "fsync", "mkdir", "unlink", "rename", "replace",
        ):
            calls[fn.__name__] += 1

    for index in range(300):
        identity = OwnerIdentity.local_main() if index == 0 else OwnerIdentity.local_user(f"user{index}")
        if index % 2:
            identity = OwnerIdentity.provider_user("feishu", f"ou_{index}")
        owner = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
        if index % 3 == 0:
            work = owner.owner_tasks_dir / "2026-01-01" / "broken" / "work"
            work.mkdir(parents=True)
            (work / "state.json").write_text("{broken")
        result = maintenance.apply_owner_retention(owner, now=datetime.fromtimestamp(200000, timezone.utc))
        assert bool(result.isolated_errors) == (index % 3 == 0)
        marker = owner.owner_data_dir / "maintenance.json"
        for now in (200000, 200001, 200000 + DAY_SECONDS):
            caplog.clear()
            with maintenance.locked_json_path(marker):
                previous = json.loads(marker.read_text()) if marker.exists() else {}
                original = sys.getprofile()
                sys.setprofile(count)
                try:
                    maintenance._write_maintenance_result(marker, result, previous, now, {})
                finally:
                    sys.setprofile(original)
            warnings = _warnings(caplog)
            assert len(warnings) == int(index % 3 == 0 and now != 200001)
            lines[now] += len(warnings)
        if index + 1 in (30, 300):
            n = index + 1
            assert calls == {"reads": 3 * n, "writes": 3 * n}
            assert lines == {200000: n // 3, 200001: 0, 200000 + DAY_SECONDS: n // 3}
