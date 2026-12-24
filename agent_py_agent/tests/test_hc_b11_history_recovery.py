"""B11：只删除可重建 SQLite，原历史文件和规范终态仍可恢复。"""

import json

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.gateway_history_restore import history_restore_supported
from agent_py_agent.agent.gateway_parts.io import write_gateway_request_once
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import (
    archive_request,
    claim_request,
    ensure_gateway_folders,
)


@pytest.fixture(autouse=True)
def _one_line_is_a_group(monkeypatch):
    # 这里核对的是 JSONL 副本本身，每写一行就发表；攒组由 test_fc_history_line_groups 核对。
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.gateway_history_index._EXPORT_GROUP_ROWS", 1)

pytestmark = pytest.mark.skipif(not history_restore_supported(), reason="原生有界目录游标")


def test_deleted_history_projection_restores_long_export_and_unprojected_terminal(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    # 已有兼容导出走旧源；后来的真实 append 走单日文件。
    paths.history.write_text('{"id":"legacy"}\n', encoding="utf-8")
    history = GatewayHistoryIndex(paths)
    long_entry = {"id": "long-export", "status": "done", "response": "中" * 100000}
    assert history.append(long_entry)
    assert len(list((paths.root / "history_segments").glob("*.jsonl"))) == 1
    assert not history.append(long_entry)

    terminal_only = {"id": "terminal-only", "ok": True, "status": "done", "response": "old attempt"}
    pending, _ = write_gateway_request_once(paths, {"id": terminal_only["id"], "kind": "ask",
                                                    "goal": "test", "metadata": {"client_input_digest": "original"}})
    claim = claim_request(paths, pending)
    assert claim is not None

    def skip_projecting(paths, response):
        assert response["id"] == terminal_only["id"]
        raise OSError("test interruption before rebuilding projection")

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "append_gateway_history_once", skip_projecting)
        archive_request(paths, claim.path, paths.done, claim.request_id, terminal_response=terminal_only,
                        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)

    canonical = paths.terminal / "terminal-only.json"
    previous = canonical.read_bytes()
    assert history.get(terminal_only["id"]) is None
    for suffix in ("", "-wal", "-shm"):
        history.path.with_name(history.path.name + suffix).unlink(missing_ok=True)

    rebuilt = GatewayHistoryIndex(paths)
    for _ in range(12):
        result = rebuilt.migrate_batch()
        assert result.get("restored", {}).get("bytes", 0) <= 256 * 1024
        if result["complete"]:
            break
    assert result["complete"]
    assert rebuilt.get("legacy") == {"id": "legacy"}
    assert rebuilt.get(long_entry["id"]) == long_entry
    assert rebuilt.get(terminal_only["id"]) == terminal_only
    assert canonical.read_bytes() == previous
    assert json.loads(previous)["execution_attempt_id"] == claim.execution_attempt_id
    assert not rebuilt.append(long_entry)
    assert not rebuilt.append(terminal_only)
    assert not (paths.inbox / "terminal-only.json").exists()



def test_only_rebuildable_history_projection_uses_normal_sync(tmp_path):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    paths = gateway_paths_from_root(tmp_path / "gateway")
    with GatewayHistoryIndex(paths).connection() as history:
        assert history.execute("PRAGMA synchronous").fetchone()[0] == 1

    with RuntimeRepository(tmp_path / "authority.sqlite3").transaction() as authority:
        assert authority.execute("PRAGMA synchronous").fetchone()[0] == 2
    with private_projection_connection(paths.root / "other-projection.sqlite3") as other:
        assert other.execute("PRAGMA synchronous").fetchone()[0] == 2
