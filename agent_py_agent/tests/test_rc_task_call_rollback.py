"""验证离线回滚命令恢复普通 TUI 和飞书 owner 的任务通话散件。"""

import json
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.observability.telemetry_ledger import _encode, _frame, _snapshot
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback


def _invoke(capsys, owner_home, *args):
    status = rollback.main(["--owner-home", str(owner_home), *args])
    return status, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rc_downgrade"])
def test_cli_downgrades_task_call_pack_only_after_offline_apply(tmp_path, capsys, monkeypatch, owner_id):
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
