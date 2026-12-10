"""MC-20261209 A：owner 审计账里规范线程已沉淀缺失的事件，按排除规则跳过并记账，不再整页永久阻塞与卡住日终。

真机形状（local/main 克隆）：审计游标停在 2026-10-16 的一页，页内线程的规范 threads/<id>.json 已不在策展所用的
会话库（另一个 workspace 的线程或已删元数据），load_report 返回 (None, None)，每轮 CURATOR_INPUT_AUDIT_THREAD_UNAVAILABLE，
2026-11-03 起日终 328 次失败。行结构取自克隆的 audit 行，正文类字段换成占位符。TUI 与飞书 owner 同一路径参数化覆盖。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store import curator_inputs as inputs
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.curator import (
    MemoryCuratorDependencies,
    MemoryCuratorIdentity,
    MemoryCuratorService,
)
from agent_py_agent.agent.memory_store.curator_models import MemoryCuratorConfig, MemoryCuratorState
from agent_py_agent.agent.memory_store.curator_run_log import CuratorRunLog
from agent_py_agent.agent.memory_store.curator_state import MemoryCuratorStateStore
from agent_py_agent.agent.memory_store.daily import DailyMemoryStore

_OWNERS = ["local/main", "feishu/ou_mc_fixture_owner"]


# 函数用途: 按克隆审计行的键集合造一行（工具轮/工具调用形状），正文类字段只放占位符。
def _audit_row(event_id: str, thread_id: str, created_at: str, *, event: str = "tool_call") -> dict[str, object]:
    return {
        "action": event, "archive_level": 3, "content_hash": "sha256:placeholder", "content_path": "",
        "content_preview": "placeholder", "created_at": created_at, "effect_outcome": "", "error_code": "",
        "event": event, "event_id": event_id, "is_dispatch": False, "operation_id": "",
        "request_id": "gwreq-1792185268-fixture", "run_id": "gwreq-1792185268-fixture", "session_id": "myagent",
        "source": "gateway", "source_ref": "", "speaker": "assistant", "status": "ok", "target": "",
        "task_id": "gwreq-1792185268-fixture", "thread_id": thread_id, "tool_call_id": "",
        "tool_name": "read_file" if event == "tool_call" else "", "tool_success": True,
    }


def _write_audit(audit: Path, rows: list[dict[str, object]]) -> None:
    audit.mkdir(parents=True, exist_ok=True)
    (audit / "2026-10-16.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat()


def _collect(store: ConversationStore, audit: Path, *, interval_seconds: int = 10_800):
    return inputs.collect_curator_inputs(
        message_source=inputs.CuratorMessageSource(store, frozenset()), audit_dir=audit,
        state=MemoryCuratorState(), config=MemoryCuratorConfig(interval_seconds=interval_seconds))


@pytest.fixture
def no_messages(monkeypatch):
    # 只隔离另一分片负责的消息发现；审计扫描、线程规范点查与排除规则均为真实实现。
    monkeypatch.setattr(inputs, "_collect_messages", lambda **_kwargs: ([], []))


def test_settled_missing_thread_events_are_skipped_with_diagnostic_and_rest_kept(tmp_path, no_messages):
    store = ConversationStore(tmp_path / "conversations")
    healthy = store.threads.create()
    old = datetime.now(timezone.utc) - timedelta(days=54)
    _write_audit(tmp_path / "audit", [
        _audit_row("raw:gone-1", "thread-8286d575a47b4c1e", _iso(old), event="assistant_tool_round"),
        _audit_row("raw:gone-2", "thread-8286d575a47b4c1e", _iso(old + timedelta(seconds=5))),
        _audit_row("raw:kept-1", healthy.thread_id, _iso(old + timedelta(seconds=9))),
        {**_audit_row("raw:host", "", _iso(old + timedelta(seconds=10)), event="tool_audit"), "thread_id": ""},
    ])
    batch = _collect(store, tmp_path / "audit")
    assert not batch.load_errors
    assert [row.event_id for row in batch.audit_events] == ["raw:kept-1", "raw:host"]
    assert batch.quarantined_audit_threads == ({"thread_id": "thread-8286d575a47b4c1e",
                                                "error_code": "AUDIT_THREAD_UNAVAILABLE",
                                                "scope_resolution": "thread_missing", "events": 2},)


@pytest.mark.parametrize("created_at", ["fresh", "missing", "unparseable"])
def test_unsettled_missing_thread_still_blocks_the_page(tmp_path, no_messages, created_at):
    store = ConversationStore(tmp_path / "conversations")
    value = {"fresh": _iso(datetime.now(timezone.utc)), "missing": "", "unparseable": "not-a-time"}[created_at]
    _write_audit(tmp_path / "audit", [_audit_row("raw:new", "thread-not-yet-published", value)])
    batch = _collect(store, tmp_path / "audit")
    assert not batch.audit_events and not batch.skipped_audit_cursor
    assert not getattr(batch, "quarantined_audit_threads", ())
    assert batch.load_errors[0]["error_code"] == "AUDIT_THREAD_UNAVAILABLE"


def test_one_fresh_event_keeps_the_whole_missing_thread_unsettled(tmp_path, no_messages):
    store = ConversationStore(tmp_path / "conversations")
    now = datetime.now(timezone.utc)
    _write_audit(tmp_path / "audit", [_audit_row("raw:a", "thread-x", _iso(now - timedelta(days=3))),
                                      _audit_row("raw:b", "thread-x", _iso(now))])
    batch = _collect(store, tmp_path / "audit")
    assert not batch.audit_events and not batch.skipped_audit_cursor
    assert batch.load_errors[0]["scope_resolution"] == "thread_unknown"


# 函数用途: 组装真实落盘的 Curator（状态/日报/候选/运行账/审计均为真实实现），owner 身份按 TUI/飞书参数化。
def _service(tmp_path: Path, owner_id: str) -> MemoryCuratorService:
    config = MemoryCuratorConfig(interval_seconds=60, turn_threshold=1, timeout_seconds=1, max_retries=0,
                                 daily_finalize_hour=0, retention_scan_slice_ms=10_000)
    service = MemoryCuratorService(config=config, dependencies=MemoryCuratorDependencies(
        backend=None, conversation_store=ConversationStore(tmp_path / "conversations"),
        audit_dir=tmp_path / "audit",
        state_store=MemoryCuratorStateStore(tmp_path / "memory" / "curator" / "state.json"),
        daily_store=DailyMemoryStore(tmp_path / "memory" / "daily"),
        candidate_service=CandidateService(tmp_path / "memory" / "candidates.jsonl"),
        run_log=CuratorRunLog(tmp_path / "memory" / "curator" / "runs"),
        identity=MemoryCuratorIdentity(provider="scripted-curator", model="mc-test", owner_id=owner_id,
                                       timezone_name="UTC")))
    return service


@pytest.mark.parametrize("owner_id", _OWNERS)
def test_run_skips_settled_missing_thread_records_reason_and_advances_cursor(tmp_path, owner_id):
    service = _service(tmp_path, owner_id)
    old = datetime.now(timezone.utc) - timedelta(days=54)
    _write_audit(tmp_path / "audit", [_audit_row(f"raw:gone-{index}", "thread-a4fe404fb692473a",
                                                 _iso(old + timedelta(seconds=index))) for index in range(3)])
    result = service.run(reason="admin")
    assert result.status == "succeeded", result
    state = service.state_store.load()
    assert state.last_processed_audit_event_id == "raw:gone-2"
    assert state.consecutive_failures == 0 and not state.last_failure_code
    record = service.run_log.recent_finished(1)[0]
    quarantine = [item for item in record.warnings if item.startswith("curator_audit_thread_quarantined=")]
    assert len(quarantine) == 1
    assert json.loads(quarantine[0].split("=", 1)[1]) == {
        "thread_id": "thread-a4fe404fb692473a", "error_code": "AUDIT_THREAD_UNAVAILABLE",
        "scope_resolution": "thread_missing", "events": 3, "effect_outcome": "skipped"}


@pytest.mark.parametrize("owner_id", _OWNERS)
def test_daily_finalize_is_no_longer_stuck_behind_a_settled_missing_thread(tmp_path, owner_id):
    service = _service(tmp_path, owner_id)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=54)
    _write_audit(tmp_path / "audit", [_audit_row(f"raw:gone-{index}", "thread-a4fe404fb692473a",
                                                 _iso(old + timedelta(seconds=index))) for index in range(3)])
    result = service.run_if_due(now=now)
    assert (result.status, result.reason, result.failure_code) == ("succeeded", "daily_finalize", "")
    state = service.state_store.load()
    assert state.last_daily_finalize_date == now.date().isoformat()
    assert state.last_processed_audit_event_id == "raw:gone-2" and state.consecutive_failures == 0
