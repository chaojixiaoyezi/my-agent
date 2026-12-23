"""验证离线回滚命令恢复普通 TUI 和飞书 owner 的任务通话散件。"""

import json
import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.observability.task_call_inspector import (
    TaskCallInspector,
    TaskCallRecord,
    compact_legacy_task_calls_slice,
)
from agent_py_agent.agent.observability.telemetry_ledger import _encode, _frame, _snapshot
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback

OWNERS = ["local/main", "providers/feishu/users/ou_rc_downgrade"]


def _invoke(capsys, owner_home, *args):
    status = rollback.main(["--owner-home", str(owner_home), "--skip-gateway", *args])
    return status, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("owner_id", OWNERS)
def test_cli_downgrades_task_call_pack_only_after_offline_apply(tmp_path, capsys, monkeypatch, owner_id):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        _check_cli_downgrades_legacy_pack_db(tmp_path, capsys, monkeypatch, owner_id)


def _check_cli_downgrades_legacy_pack_db(tmp_path, capsys, monkeypatch, owner_id):
    owner_home = tmp_path / "owners" / owner_id
    owner_home.mkdir(parents=True)
    db_path = owner_home / "runtime.db"
    RuntimeRepository(db_path)
    inspector = TaskCallInspector(owner_home, owner_id=owner_id)
    task_id = "task-call-rollback"
    title = "离线回滚任务"
    rounds = [
        {"round_id": "first", "prompt_tokens": 11},
        {"round_id": "second", "prompt_tokens": 19},
    ]
    inspector.upsert_task_call({"task_id": task_id, "title": title, "started_at": 1})
    for row in rounds:
        inspector.append_round(task_id, row, include_rounds=False)

    telemetry = owner_home / "data" / "telemetry"
    index = telemetry / "task_calls.sqlite3"
    segments = telemetry / "task_calls_segments"
    loose = telemetry / "task_calls"
    metadata = loose / f"{task_id}.json"
    round_file = loose / f"{task_id}.rounds.jsonl"
    original_segments = {path.name: path.read_bytes() for path in segments.glob("*.jsonl")}
    original_index = index.read_bytes()
    assert original_segments
    assert not metadata.exists() and not round_file.exists()

    def unexpected_downgrade(_owner_home):
        pytest.fail("只读预览不能调用任务通话降级写入器")

    with monkeypatch.context() as patch:
        patch.setattr(rollback, "downgrade_task_call_pack_for_rollback", unexpected_downgrade)
        status, preview = _invoke(capsys, owner_home)
        assert status == 0 and preview["state"] == "preview", preview
        assert preview["effect_outcome"] == "not_started"

    with closing(sqlite3.connect(db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("BEGIN IMMEDIATE")
        status, refused = _invoke(capsys, owner_home, "--apply")
        assert status == 2 and refused["error_code"] == "ACTIVE_WRITER_PRESENT", refused
        assert refused["effect_outcome"] == "not_started"
        writer.rollback()

    with closing(sqlite3.connect(index)) as pack_writer:
        pack_writer.execute("BEGIN IMMEDIATE")
        status, refused = _invoke(capsys, owner_home, "--apply")
        assert status == 2 and refused["error_code"] == "TASK_CALL_PACK_ROLLBACK_BLOCKED", refused
        assert refused["effect_outcome"] == "not_started"
        pack_writer.rollback()

    assert index.read_bytes() == original_index
    assert {path.name: path.read_bytes() for path in segments.glob("*.jsonl")} == original_segments
    assert not metadata.exists() and not round_file.exists()
    assert not list(telemetry.glob("task_calls_rollback.*"))

    status, applied = _invoke(capsys, owner_home, "--apply")
    assert status == 0 and applied["state"] == "ready", applied
    assert applied["effect_outcome"] == "committed"
    pack = applied["task_call_pack"]
    assert pack["complete"] is True and pack["restored"] == 2, pack
    archive = owner_home / pack["archived_pack"]
    assert archive.parent == telemetry and archive.name.startswith("task_calls_rollback.")
    assert (archive / index.name).is_file()
    assert {path.name: path.read_bytes() for path in (archive / segments.name).glob("*.jsonl")} == original_segments
    assert not index.exists() and not segments.exists()

    # 在散件上逐项核对旧格式的元数据、轮次帧和物理绑定。
    restored = json.loads(metadata.read_bytes())
    generation, stamp = _snapshot(owner_home, task_id)
    assert (restored["owner_id"], restored["task_id"], restored["title"]) == (owner_id, task_id, title)
    assert restored["_rounds"]["generation"] == generation
    assert restored["_rounds"]["stamp"] == stamp
    assert restored["_rounds"]["count"] == len(rounds)
    expected_rounds = "".join(_encode(_frame(generation, seq, row)) for seq, row in enumerate([None, *rounds]))
    assert round_file.read_bytes() == expected_rounds.encode("utf-8")
    assert inspector.get_task_call(task_id)["rounds"] == rounds

    before_retry = [(path.stat().st_ino, path.read_bytes()) for path in (metadata, round_file)]
    status, repeated = _invoke(capsys, owner_home, "--apply")
    assert status == 0 and repeated["state"] == "ready", repeated
    assert repeated["effect_outcome"] == "not_started"
    assert [(path.stat().st_ino, path.read_bytes()) for path in (metadata, round_file)] == before_retry
    assert list(telemetry.glob("task_calls_rollback.*")) == [archive]
    assert not index.exists() and not segments.exists()


def _telemetry_files(owner_home):
    telemetry = owner_home / "data" / "telemetry"
    return {
        path.relative_to(telemetry): (path.stat().st_ino, path.read_bytes())
        for path in telemetry.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("owner_id", OWNERS)
def test_append_refuses_gap_after_archived_legacy_round(tmp_path, owner_id):
    owner_home = tmp_path / "owners" / owner_id
    task_id = "legacy-round-gap"
    loose = owner_home / "data" / "telemetry" / "task_calls"
    loose.mkdir(parents=True)
    metadata = loose / f"{task_id}.json"
    round_file = loose / f"{task_id}.rounds.jsonl"
    row = TaskCallRecord(task_id, owner_id=owner_id, started_at=1).to_dict()
    generation = "a" * 64
    first, second, third = [{"round_id": f"call-{seq}"} for seq in range(1, 4)]
    prefix = (_encode(_frame(generation, 0, None)) + _encode(_frame(generation, 1, first))).encode()

    def publish_legacy_rounds(body, count):
        round_file.write_bytes(body)
        row["_rounds"] = dict(generation=generation, count=count, stamp=_snapshot(owner_home, task_id)[1])
        metadata.write_text(_encode(row), encoding="utf-8")

    publish_legacy_rounds(prefix, 1)
    # 固定迁移前的旧元数据版本，保证后续旧写覆盖归档摘要，无需等待文件系统时钟。
    os.utime(metadata, (1, 1))
    receipt = compact_legacy_task_calls_slice(owner_home, max_entries=16, max_ms=5000, allow_unlink=False)
    assert receipt["complete"] and receipt["packed"] == 2, receipt
    inspector = TaskCallInspector(owner_home, owner_id=owner_id)
    assert inspector.get_task_call(task_id)["rounds"] == [first]

    # 第二轮单帧合法，只有与已归档轮次接续时才能识别缺号。
    publish_legacy_rounds(prefix + _encode(_frame(generation, 3, second)).encode(), 2)
    before = _telemetry_files(owner_home)
    with pytest.raises(ValueError, match="^TASK_PACK_ROUND_SEQUENCE_CONFLICT$"):
        inspector.append_round(task_id, third, include_rounds=False)
    assert _telemetry_files(owner_home) == before

    publish_legacy_rounds(prefix + _encode(_frame(generation, 2, second)).encode(), 2)
    inspector.append_round(task_id, third, include_rounds=False)
    assert inspector.get_task_call(task_id)["rounds"] == [first, second, third]


@pytest.mark.parametrize("owner_id", OWNERS)
def test_append_refuses_changed_packed_round_watermark(tmp_path, owner_id):
    owner_home = tmp_path / "owners" / owner_id
    owner_home.mkdir(parents=True)
    inspector = TaskCallInspector(owner_home, owner_id=owner_id)
    task_id = "packed-watermark"
    first = {"round_id": "call-1"}
    second = {"round_id": "call-2"}
    inspector.upsert_task_call({"task_id": task_id, "started_at": 1})
    inspector.append_round(task_id, first, include_rounds=False)
    assert not (owner_home / "data" / "telemetry" / "task_calls.sqlite3").exists()
    index = owner_home / "runtime.db"

    with closing(sqlite3.connect(index)) as db:
        # 保留真实帧与摘要，仅制造索引尾轮次与摘要已确认水位不一致。
        with db:
            changed = db.execute("UPDATE telemetry_rounds SET last_seq=2 WHERE task_id=? AND last_seq=1", (task_id,))
            assert changed.rowcount == 1
        before = _telemetry_files(owner_home)
        with pytest.raises(ValueError, match="^TASK_PACK_ROUND_WATERMARK_CHANGED$"):
            inspector.append_round(task_id, second, include_rounds=False)
        assert _telemetry_files(owner_home) == before
        with db:
            restored = db.execute("UPDATE telemetry_rounds SET last_seq=1 WHERE task_id=? AND last_seq=2", (task_id,))
            assert restored.rowcount == 1

    inspector.append_round(task_id, second, include_rounds=False)
    assert inspector.get_task_call(task_id)["rounds"] == [first, second]
