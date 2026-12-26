"""退回旧版：个人库里每一张旧版没有的表，都要登记导出函数，并且真的能写回旧文件。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent import run_intent_index
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lane_proof import EmptyWakeProofs
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback
from agent_py_agent.cli.kept_export import (
    GATEWAY_PROJECTIONS,
    PERSON_PROJECTIONS,
    count_gateway,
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


def test_every_new_table_of_a_person_has_an_export_and_goes_back_to_files(tmp_path: Path, monkeypatch) -> None:
    owner = _person(tmp_path)
    # 空目录证明在首次核实通配目录后才建表，仍要逐表核对登记和清空。
    (owner / "memory_archive/runtime_facts/old").mkdir(parents=True)
    # 普通读不再取写权，空目录证明只在已有写事务中保存。
    with kept_files.transaction(owner, scope="user", durable=True) as conn, monkeypatch.context() as patch:
        patch.setattr(cache_freshness, "cache_entry_trustworthy", lambda stamp: True)
        assert kept_files._scan_reappeared_legacy_files(owner, kept_files.FAMILIES["user_runtime_fact_task"]) == []
        conn.execute("""INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
                        VALUES('e','attempt_recovered','attempt','run','{"operator":"foreground-user-turn"}',1)""")
    before = _tables(owner)
    assert before["kept_legacy_empty"] == 1
    assert "pending_foreground_recoveries" in PERSON_PROJECTIONS
    assert before["pending_foreground_recoveries"] == 1
    new_tables = set(before) - _TABLES_OF_1208 - {"kept_files", "kept_families"}
    registered = [*PERSON_PROJECTIONS, *(name for tables, _export in (*person_table_exports(), *person_exports_after_files()) for name in tables)]
    assert sorted(registered) == sorted(new_tables)
    assert before["conversation_guidance_entries"] == before["conversation_observations"] == 1

    written = export_person(owner)

    after = _tables(owner)
    assert after["runtime_events"] == before["runtime_events"]
    assert "pending_foreground_recoveries" not in after
    assert not {name: count for name, count in after.items() if count and name not in _TABLES_OF_1208}
    text = b"".join(path.read_bytes() for path in written).decode("utf-8", errors="replace")
    assert "退回后还要看得到" in text and "退回后还要处理" in text
    assert export_person(owner) == []


def test_an_unreadable_line_of_an_observation_receipt_goes_back_too(tmp_path: Path) -> None:
    owner = _person(tmp_path)
    broken = b'{"id": "obs-9", "at": '
    with kept_files.transaction(owner, scope="user", durable=True) as conn:
        conn.execute("INSERT INTO conversation_guidance_errors (conv_scope, queue_name, byte_offset, error_text, raw_bytes) "
                     "VALUES ('conversations', '.conversations-observation-acks.jsonl', 0, 'cut off', ?)", (broken,))
    export_person(owner)
    assert broken in (owner / ".conversations-observation-acks.jsonl").read_bytes()
    assert _tables(owner)["conversation_guidance_errors"] == 0


def test_an_emptied_store_goes_back_as_an_empty_list(tmp_path: Path) -> None:
    owner = _person(tmp_path)
    facts = owner / "memory_archive" / "runtime_facts"
    run_intent_index.update_locator(facts, "fact-1", {"request_id": "req-1", "run_id": "run-1"}, limit=8, updated_at_ns=1)
    with kept_files.transaction(owner, scope="user", durable=True) as conn:
        conn.execute("DELETE FROM runtime_fact_locators")
    export_person(owner)
    [index] = facts.parent.glob(".runtime_facts.*.json")
    assert json.loads(index.read_text(encoding="utf-8"))["entries"] == []


def test_a_refused_way_back_leaves_the_gateway_as_it_is(tmp_path: Path, monkeypatch, capsys) -> None:
    owner, gateway = _person(tmp_path), tmp_path / "gateway"
    gateway.mkdir()
    kept_files.enable_gateway_on_startup(gateway)
    receipt = gateway / "input_receipts" / "req-1.json"
    kept_files.write(receipt, b"{}")
    kept_files.close_connections()
    monkeypatch.setitem(rollback._ROLLBACK_SEGMENT_HANDLERS, "compact_legacy_tool_result_blobs_slice",
                        lambda *_args, **_options: rollback._receipt(state="refused", owner="alice"))
    assert rollback.main(["--owner-home", str(owner), "--gateway-root", str(gateway), "--apply"]) == 2
    assert '"refused"' in capsys.readouterr().out
    assert not receipt.exists() and kept_files.read(receipt) == b"{}"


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
    index = OwnerActivityIndex(kept_files.db_path_for_root(gateway, "gateway"))
    index.note_facts(("local", "main", "main"), False, False, revision=1, digest="quiet")
    with kept_files.transaction(gateway, scope="gateway", durable=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM gw_owner_quiet").fetchone()[0] == 1
        conn.execute("CREATE TABLE gw_ingress_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO gw_ingress_meta VALUES ('covered', '1')")
    assert export_gateway(gateway) == []
    with closing(sqlite3.connect(gateway / "gateway_state.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM gw_ingress_meta").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM gw_owner_quiet").fetchone()[0] == 0


# 函数用途: 模拟导出中断后只剩孤儿核对行或空唤醒文件。两者都能单独触发清理，且不碰旁边的文件。
def test_gateway_projection_only_restarts_export(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli.gateway_loops import _GatewayOrphanReconciler
    from agent_py_agent.tests.test_gateway_cold_wake_slices import _context

    context = _context(tmp_path)
    gateway = tmp_path / "gateway"
    gateway.mkdir()
    context.paths = gateway_paths_from_root(gateway)
    controller = _GatewayOrphanReconciler(context)
    try:
        controller._remember_orphan_page([("providers/feishu/users/old", time.time_ns(), "checked")])
    finally:
        controller._shutdown_executors()
    with kept_files.read_connection(gateway) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orphan_checked").fetchone()[0] == 1
    assert any(count_gateway(gateway))
    assert export_gateway(gateway) == []
    with kept_files.read_connection(gateway) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orphan_checked").fetchone()[0] == 0
    assert count_gateway(gateway) == (0, 0)

    book = EmptyWakeProofs(gateway, capacity=2000)
    for number in range(book.capacity):
        book.note(book.token(("feishu", "user", str(number)), gateway / str(number), (number,)))
    book.flush()
    proof = gateway.joinpath(*book.parts)
    other = proof.with_name("other.bin")
    other.write_bytes(b"keep")
    assert proof.is_file() and any(count_gateway(gateway))
    assert export_gateway(gateway) == []
    assert not proof.exists() and other.read_bytes() == b"keep"
    assert count_gateway(gateway) == (0, 0)
    assert export_gateway(gateway) == []
    # 同名的多链接文件不属于空库证明，回退不能移走。
    proof.hardlink_to(other)
    assert export_gateway(gateway) == []
    assert proof.samefile(other) and other.read_bytes() == b"keep"
