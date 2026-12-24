"""退回旧版：个人库里每一张旧版没有的表，都要登记导出函数，并且真的能写回旧文件。"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.kept_export import (
    GATEWAY_PROJECTIONS,
    PERSON_PROJECTIONS,
    export_gateway,
    export_person,
    gateway_table_exports,
    person_exports_after_files,
    person_table_exports,
)

# 旧版（1208）的个人库里就有的表，它自己会读，不用导。
_TABLES_OF_1208 = frozenset(["agent_attempts", "agent_runs", "artifact_records", "attempt_tool_generations", "delegations", "id_path_mapping", "inbox_entries", "llm_call_records", "memory_feedback_receipts", "metadata", "outbox_entries", "publish_operations", "resource_locks", "resource_mutations", "root_claims", "runtime_events", "task_runs", "tasks", "thread_stop_fences", "tool_operation_result_blob_orphans", "tool_operation_result_blobs", "tool_operation_tombstones", "tool_operations", "wake_queue", "workspace_bindings"])


# 函数用途: 建一个有一条插话、一条观察的人，返回他的目录。
def _person(tmp_path: Path) -> Path:
    owner = tmp_path / "home" / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    store = ConversationStore(owner / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u-1", "now": 100.0}).thread_id
    store.guidance.append_once({"target_type": "thread", "target_id": thread, "message": "退回后还要看得到",
                                "metadata": {"thread_id": thread, "expected_turn_id": "turn-1"}}, dedupe_key="dk-1")
    store.observations.append({"thread_id": thread, "requires_main_agent": True, "summary": "退回后还要处理", "now": 110.0})
    return owner


def _tables(owner: Path) -> dict[str, int]:
    kept_files.close_connections(owner, scope="user")
    with closing(sqlite3.connect(owner / "runtime.db")) as conn:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in names if not name.startswith("sqlite_")}


def test_every_new_table_of_a_person_has_an_export_and_goes_back_to_files(tmp_path: Path) -> None:
    owner = _person(tmp_path)
    before = _tables(owner)
    new_tables = set(before) - _TABLES_OF_1208 - {"kept_files", "kept_families"}
    registered = [*PERSON_PROJECTIONS, *(name for tables, _export in (*person_table_exports(), *person_exports_after_files()) for name in tables)]
    assert sorted(registered) == sorted(new_tables)
    assert before["conversation_guidance_entries"] == before["conversation_observations"] == 1

    written = export_person(owner)

    after = _tables(owner)
    assert not {name: count for name, count in after.items() if count and name not in _TABLES_OF_1208}
    text = b"".join(path.read_bytes() for path in written).decode("utf-8", errors="replace")
    assert "退回后还要看得到" in text and "退回后还要处理" in text
    assert export_person(owner) == []


def test_every_table_of_the_gateway_database_is_registered(tmp_path: Path) -> None:
    agent = Path(kept_files.__file__).resolve().parents[1]
    named = {name for path in agent.rglob("*.py")
             for name in re.findall(r"\b((?:gw_ingress|gw_seg|gw_orphan|gw_status|gw_owner|gw_deadline|ch_delivery)_[a-z_]+)\b *\(",
                                    path.read_text(encoding="utf-8"))
             if "CREATE TABLE" in path.read_text(encoding="utf-8")}
    exported = {name for tables, _export in gateway_table_exports() for name in tables}
    assert not exported & set(GATEWAY_PROJECTIONS)
    assert named - (exported | set(GATEWAY_PROJECTIONS)) == set()

    gateway = tmp_path / "gateway"
    gateway.mkdir()
    with kept_files.transaction(gateway, scope="gateway", durable=True) as conn:
        conn.execute("CREATE TABLE gw_ingress_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO gw_ingress_meta VALUES ('covered', '1')")
    assert export_gateway(gateway) == []
    with closing(sqlite3.connect(gateway / "gateway_state.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM gw_ingress_meta").fetchone()[0] == 0
