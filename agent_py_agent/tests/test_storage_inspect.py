"""实际 CLI 解析与只读目录检查；所有资料由本测试在 tmp_path 创建。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime

import pytest

from agent_py_agent.agent.local_storage.segment_store import (
    SegmentRecord,
    SegmentStore,
    initialize_segments,
)
from agent_py_agent.cli.parser import build_parser, main
from agent_py_agent.cli.storage_inspect import inspect_storage


def _listing(home):
    return {
        str(p.relative_to(home)): (p.stat().st_mtime_ns,
                                   hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
        for p in (home, *home.rglob("*"))
    }


def _seed(root, scope, *, stream="usage", filename="owner_state.sqlite3"):
    root.mkdir(parents=True)
    path = root / filename
    with closing(sqlite3.connect(path)) as db:
        initialize_segments(db)
        store = SegmentStore(root, db, scope=scope, stream=stream)
        stamp = datetime(2026, 12, 14, tzinfo=UTC).timestamp()
        store.append(SegmentRecord("hidden-key", "1", stamp, b"hidden-data"))
        store.append(SegmentRecord("other", "1", stamp + 32 * 86400, b"other-data"))
    return path


def test_cli_and_date_filter_create_nothing(tmp_path, capsys):
    assert inspect_storage(tmp_path)["status"] == "snapshot_unavailable"
    local = tmp_path / "owners" / "local" / "main"
    _seed(local, "local/main")
    _seed(local / "workspace/runtime/services/gateway", "gateway",
          stream="gateway_response", filename="gateway_queue.sqlite3")
    _seed(tmp_path / "owners/providers/example/users/sample", "providers/example/users/sample")
    before = _listing(tmp_path)
    args = ["storage", "inspect", "--home", str(tmp_path), "--owner", "local/main",
            "--date", "2026-12-14", "--json"]
    assert build_parser().parse_args(args).storage_command == "inspect"
    assert build_parser().parse_args(["dev", *args]).func.__name__ == "cmd_storage_inspect"
    assert main(["--config", str(tmp_path / "unused.yaml"), *args]) == 0
    raw = capsys.readouterr().out
    assert "hidden-key" not in raw and "hidden-data" not in raw
    result = json.loads(raw)
    assert main(["dev", *args]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert result["status"] == "ok"
    assert {p["stream"] for p in result["parts"]} == {"usage", "gateway_response"}
    row = result["parts"][0]
    assert row["period"] == "month" and row["part"] == row["count"] == 1
    assert row["committed_end"] > 0 and row["min_time"] == row["max_time"]
    assert row["name"] == "month-2026-12-01-part-000001-from-2026-12-14.jsonl"
    assert row["state"] == "closed" and row["retention_reason"] == "no_expiry"
    assert len(inspect_storage(tmp_path)["parts"]) == 6
    assert inspect_storage(tmp_path, day=date(2026, 12, 12))["parts"] == []
    assert _listing(tmp_path) == before


@pytest.mark.parametrize("mode", ["missing", "corrupt", "active_wal", "cold_wal"])
def test_unavailable_without_safe_snapshot(tmp_path, mode):
    root = tmp_path / "owners/local/main"
    root.mkdir(parents=True)
    path = root / "owner_state.sqlite3"
    db = None
    if mode == "corrupt":
        path.write_bytes(b"not-a-database")
    if mode.endswith("wal"):
        db = sqlite3.connect(path)
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        initialize_segments(db)
        if mode == "cold_wal":
            db.close()
            db = None
    try:
        before = _listing(tmp_path)
        result = inspect_storage(tmp_path, owner="local/main")
        assert result["status"] == ("ok" if mode == "cold_wal" else "snapshot_unavailable")
        assert not result["parts"]
        assert _listing(tmp_path) == before
    finally:
        if db:
            db.close()
