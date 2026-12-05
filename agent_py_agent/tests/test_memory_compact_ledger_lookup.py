from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.memory_archive import compact_apply
from agent_py_agent.agent.memory_archive.compact import MemoryCompactPlanOptions
from agent_py_agent.agent.memory_archive.compact_auto import (
    MemoryCompactAutoCycleOptions,
    run_memory_compact_auto_cycle,
)
from agent_py_agent.agent.memory_archive.compact_resume import (
    MemoryCompactResumeOptions,
    build_memory_compact_resume,
)
from agent_py_agent.agent.memory_archive.compact_resume import io as resume_io
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.memory_compact_support import write_compact_fixture

_PLAN = MemoryCompactPlanOptions(session_id="session-compact", request_id="request-compact")


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_compact_ledger")])
def compact_root(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    root = resolve_owner_home(tmp_path / "home", request.param).home_dir
    write_compact_fixture(root)
    return root


def _auto(root: Path) -> dict:
    return run_memory_compact_auto_cycle(root, MemoryCompactAutoCycleOptions(
        current_tokens=95, max_context_tokens=100, plan_options=_PLAN, allow_apply=True,
    ))


def _seed_legacy_ledger(apply_result: dict, count: int) -> None:
    row = compact_apply.ledger_record(apply_result)
    scope_ledger = Path(apply_result["refs"]["apply_ledger"])
    global_ledger = Path(apply_result["refs"]["global_apply_ledger"])
    with scope_ledger.open("wb") as handle:
        for cycle in range(1, count + 1):
            apply_id = f"apply-1203-{cycle:05}"
            row.update(apply_id=apply_id, event_id=apply_id)
            row["refs"] = {"metadata": str(scope_ledger.with_name(f"{apply_id}.json"))}
            row["lineage"] = {"cycle_index": cycle}
            handle.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")
    shutil.copyfile(scope_ledger, global_ledger)


def test_auto_successor_and_direct_resume_read_a_constant_number_of_rows(compact_root, monkeypatch):
    first = _auto(compact_root)["apply_result"]
    _seed_legacy_ledger(first, 10_000)
    rows_read = 0
    original = compact_apply._decode_ledger_record

    def count_decode(line):
        nonlocal rows_read
        rows_read += bool(line.strip())
        return original(line)

    def unexpected_bare_lookup(*args):
        pytest.fail("自动恢复访问了全局裸 ID 定位")

    monkeypatch.setattr(compact_apply, "_decode_ledger_record", count_decode)
    monkeypatch.setattr(resume_io, "_decode_ledger_record", count_decode)
    monkeypatch.setattr(resume_io, "_metadata_path_from_global_ledger", unexpected_bare_lookup)
    second = _auto(compact_root)
    third = _auto(compact_root)

    assert second["apply_result"]["lineage"]["previous_apply_id"] == "apply-1203-10000"
    assert second["resume_result"]["lineage"]["cycle_index"] == 10_001
    assert third["resume_result"]["lineage"]["previous_apply_id"] == second["apply_id"]
    assert third["resume_result"]["lineage"]["cycle_index"] == 10_002
    assert second["allowed_to_continue"] and third["allowed_to_continue"]
    assert rows_read == 4


def test_bare_id_index_rebuilds_and_preserves_legacy_rows(compact_root, monkeypatch):
    monkeypatch.setattr(compact_apply, "_supports_dir_fd", lambda: False)
    first = _auto(compact_root)
    assert first["allowed_to_continue"]
    result = first["apply_result"]
    metadata = Path(result["refs"]["metadata"])
    ledger = Path(result["refs"]["global_apply_ledger"])
    index = ledger.with_name("ledger.index.sqlite3")

    legacy = compact_apply.ledger_record(result)
    legacy.pop("apply_id")
    legacy["version"] = 1
    legacy.pop("schema")
    legacy_line = json.dumps(legacy).encode()
    ledger.write_bytes(b'{"broken":\n' + legacy_line)
    assert resume_io.resolve_compact_metadata_path(compact_root, first["apply_id"]) == metadata

    with ledger.open("ab") as handle:
        handle.write(b'\n{"torn":')
    second = _auto(compact_root)
    second_metadata = Path(second["apply_result"]["refs"]["metadata"])
    assert resume_io.resolve_compact_metadata_path(compact_root, second["apply_id"]) == second_metadata
    index.write_bytes(b"broken derived index")
    assert resume_io.resolve_compact_metadata_path(compact_root, first["apply_id"]) == metadata
    assert index.read_bytes().startswith(b"SQLite format 3\x00")


@pytest.mark.parametrize(("error_type", "reason", "retryable"), [
    (RuntimeDatabaseDeferred, "sqlite_connection_capacity", True),
    (RuntimeDatabaseRecoveryRequired, "connection_generation_conflict", False),
])
def test_bare_id_admission_deferral_preserves_structured_error(compact_root, monkeypatch, error_type, reason, retryable):
    first = _auto(compact_root)["apply_result"]
    _seed_legacy_ledger(first, 10_000)
    error = error_type(reason, effect_outcome="not_started")

    def reject_connection(*args, **kwargs):
        raise error

    def unexpected_ledger_scan(line):
        pytest.fail("连接未获准时不能回退全量账本扫描")

    monkeypatch.setattr(sqlite_pool, "reserve_sqlite_connection_waiting", reject_connection)
    monkeypatch.setattr(resume_io, "_decode_ledger_record", unexpected_ledger_scan)
    result = build_memory_compact_resume(compact_root, MemoryCompactResumeOptions(apply_ref=first["apply_id"]))

    assert result["status"] == "blocked_compact_metadata_load_error"
    report = result["metadata_load_error"]
    assert report["error_code"] == error.error_code
    assert report["reason"] == reason
    assert report["retryable"] is retryable
    assert report["effect_outcome"] == "not_started"
    assert result["next_actions"] == [report["next_action"]]


@pytest.mark.parametrize(("field", "bad_value", "code"), [
    ("apply_id", "apply-other", "COMPACT_METADATA_ID_MISMATCH"),
    ("scope", {"run_id": "other"}, "COMPACT_METADATA_SCOPE_MISMATCH"),
    ("runtime_owner", ["subagent_run", "other"], "COMPACT_METADATA_OWNER_MISMATCH"),
    ("compact_status", "blocked_self_check_failed", "COMPACT_METADATA_NOT_RESTORE_READY"),
    ("scope_ledger_offset", 1, "COMPACT_METADATA_COMMIT_MISMATCH"),
])
def test_direct_metadata_rejects_changed_identity(compact_root, field, bad_value, code):
    result = _auto(compact_root)["apply_result"]
    metadata = Path(result["refs"]["metadata"])
    altered = json.loads(metadata.read_bytes())
    altered[field] = bad_value
    metadata.write_text(json.dumps(altered), encoding="utf-8")

    with pytest.raises(resume_io.CompactMetadataRefError, match=code):
        with resume_io.validated_committed_compact_ref(compact_root, result, result["scope"], ("main_agent", "")):
            pytest.fail("身份校验失败的压缩产物不能进入恢复")


def test_direct_metadata_rejects_symlink(compact_root, tmp_path):
    result = _auto(compact_root)["apply_result"]
    canonical = Path(result["refs"]["metadata"])
    copied = tmp_path / "linked-owner.json"
    canonical.rename(copied)
    try:
        canonical.symlink_to(copied)
    except OSError:
        pytest.skip("当前用户不能创建符号链接")

    with pytest.raises(resume_io.CompactMetadataRefError, match="COMPACT_METADATA_UNREADABLE"):
        with resume_io.validated_committed_compact_ref(compact_root, result, result["scope"], ("main_agent", "")):
            pytest.fail("路径别名不能作为已提交恢复引用")


def test_interrupted_metadata_publication_does_not_advance_predecessor(compact_root, monkeypatch):
    first = _auto(compact_root)
    original = compact_apply._write_json

    def fail_metadata(path, payload):
        if payload.get("event_type") == "memory_compact_apply":
            raise OSError("injected metadata publication failure")
        return original(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(compact_apply, "_write_json", fail_metadata)
        with pytest.raises(OSError, match="injected metadata publication failure"):
            _auto(compact_root)

    recovered = _auto(compact_root)
    assert recovered["apply_result"]["lineage"]["previous_apply_id"] == first["apply_id"]
    assert recovered["resume_result"]["lineage"]["cycle_index"] == 2
    assert recovered["allowed_to_continue"]
