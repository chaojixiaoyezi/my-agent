"""T8-05：无库工作区删除到期段或到期隔离段失败时回执不再报 ok；读不出的段沿有库分支口径只记错误、照常 ok。"""
from __future__ import annotations

import os

import pytest

from agent_py_agent.agent.local_storage import event_segment_proofs as proofs
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_s8_13_catchup_pacing_and_events_daily import (  # noqa: F401
    _seal,
    old_workspace,
)


# 函数用途: 删除到期段失败时段仍在原处，store 回执 ok 为假并带具体错误。
def test_failed_segment_deletion_is_not_reported_ok(old_workspace, monkeypatch):  # noqa: F811
    _, directory, segments, now, old = old_workspace
    segment = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    real = proofs.unlink_file_beneath

    # 函数用途: 拒绝删除段本身，其余（manifest）照常。
    def refuse_segment(root, parts):
        if parts == (segment.name,):
            raise PermissionError(13, "unlink refused", segment.name)
        return real(root, parts)

    monkeypatch.setattr(proofs, "unlink_file_beneath", refuse_segment)
    result = owner_maintenance._maintain_event_store(directory, now=now, age_before=now)
    assert result["executed"] is True and result["ok"] is False
    assert [error["code"] for error in result["errors"]] == ["event_segment_expiration_failed"]
    assert segment.is_file()


# 函数用途: 删除到期隔离段失败（隔离目录不可写）时回执 ok 为假，隔离段仍在。
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX directory permissions as non-root")
def test_failed_quarantine_expiration_is_not_reported_ok(old_workspace):  # noqa: F811
    _, directory, segments, now, old = old_workspace
    quarantine = segments / proofs.EVENT_SEGMENT_QUARANTINE_DIRNAME
    quarantine.mkdir()
    kept = _seal(quarantine, "2026-06-25.jsonl", "quarantined", old)
    quarantine.chmod(0o500)
    try:
        result = owner_maintenance._maintain_event_store(directory, now=now, age_before=now)
    finally:
        quarantine.chmod(0o700)
    assert result["ok"] is False
    assert "event_quarantine_expiration_failed" in [error["code"] for error in result["errors"]]
    assert kept.is_file()


# 函数用途: 读不出的段（无读权限）只记错误、不动它，回执照常 ok（与有库分支一致）。
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX file permissions as non-root")
def test_unreadable_segment_keeps_the_receipt_ok(old_workspace):  # noqa: F811
    _, directory, segments, now, old = old_workspace
    segment = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    segment.chmod(0o000)
    try:
        result = owner_maintenance._maintain_event_store(directory, now=now, age_before=now)
    finally:
        segment.chmod(0o600)
    assert result["ok"] is True
    assert [error["code"] for error in result["errors"]] == ["event_segment_unreadable"]
    assert segment.is_file()
