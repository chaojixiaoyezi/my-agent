"""G175 场景 5 与 6a-6e：运行中甲的 local.db 写坏，及甲 runtime.db 单行写坏。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_py_agent.tests.support.g175_damage_running import (
    G175GatewayHarness,
    G175MockLLMServer,
    corrupt_middle_pages,
    current_log_size,
    default_three_users,
    run_sqlite_sql,
)

pytestmark = pytest.mark.slow  # 真网关边跑边弄坏库，一条半分钟以上


def _run_scenario(tmp_path: Path, scenario: str, damage_fn) -> None:
    mock_llm = G175MockLLMServer()
    mock_llm.start()
    harness = G175GatewayHarness(
        tmp_path=tmp_path,
        scenario=scenario,
        mock_llm=mock_llm,
        users=default_three_users(scenario),
    )
    try:
        harness.start()
        harness.seed_two_questions_each()
        log_offset = current_log_size(harness)
        damage_fn(harness)
        live_report = harness.verify_post_damage_while_running(log_offset=log_offset)
        restart_report = harness.restart_and_verify_all_users(check_monitor=True)
        print(f"[G175:{scenario}] live={live_report} restart={restart_report}")
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_5_local_db_corrupted_middle(tmp_path: Path) -> None:
    """场景 5：运行中把甲的 local_store/local.db 中间写坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        local_db = harness.owner_local_db(harness.jia)
        if not local_db.is_file():
            local_db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(local_db))
            conn.execute("CREATE TABLE IF NOT EXISTS records (id INTEGER PRIMARY KEY, body TEXT)")
            for i in range(64):
                conn.execute("INSERT INTO records(body) VALUES (?)", (f"seed-{i}-" + "x" * 256,))
            conn.commit()
            conn.close()
        corrupt_middle_pages(local_db, page_size=4096, num_pages=2)

    _run_scenario(tmp_path, "s5_local_db", _damage)


def test_6a_corrupt_packed_thread_snapshot_row(tmp_path: Path) -> None:
    """场景 6a：运行中把甲 runtime.db 里压着存的会话快照行改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        changed = run_sqlite_sql(
            db_path,
            "UPDATE kept_files SET body = ? WHERE family IN ('user_conv_thread', 'user_ws_conv_thread')",
            (b"\x89BAD_PACKED_THREAD_SNAPSHOT\x00\xff",),
        )
        assert changed >= 1, f"未在 {db_path} 找到 user_conv_thread/user_ws_conv_thread 行"

    _run_scenario(tmp_path, "s6a_thread_row", _damage)


def test_6b_corrupt_usage_event_raw_line_row(tmp_path: Path) -> None:
    """场景 6b：运行中把甲 runtime.db 里压着存的用量行 model_usage_events.raw_line 改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        changed = run_sqlite_sql(
            db_path,
            "UPDATE model_usage_events SET raw_line = ? WHERE rowid = (SELECT MIN(rowid) FROM model_usage_events)",
            (b"\xff\x00NOT_VALID_USAGE_JSON_OR_ZLIB",),
        )
        if changed == 0:
            run_sqlite_sql(
                db_path,
                "INSERT INTO model_usage_events(space, thread_id, byte_offset, event_id, scope_key, created_at, row_kind, raw_line) "
                "VALUES ('default', ?, 0, 'corrupt-ev-1', 'thread', 1700000000.0, 0, ?)",
                (harness.jia.conversation_id, b"\xff\x00NOT_VALID_USAGE_JSON_OR_ZLIB"),
            )

    _run_scenario(tmp_path, "s6b_usage_event", _damage)


def test_6c_corrupt_usage_totals_state_row(tmp_path: Path) -> None:
    """场景 6c：运行中把甲 runtime.db 里用量合计 model_usage_totals.state 改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        changed = run_sqlite_sql(
            db_path,
            "UPDATE model_usage_totals SET state = ?",
            (b"\xfe\xedCORRUPT_TOTALS_STATE",),
        )
        if changed == 0:
            run_sqlite_sql(
                db_path,
                "INSERT INTO model_usage_totals(space, thread_id, scope_key, last_offset, state) "
                "VALUES ('default', ?, 'thread', 128, ?)",
                (harness.jia.conversation_id, b"\xfe\xedCORRUPT_TOTALS_STATE"),
            )

    _run_scenario(tmp_path, "s6c_usage_totals", _damage)


def test_6d_corrupt_search_rows_waiting_body(tmp_path: Path) -> None:
    """场景 6d：运行中把甲 runtime.db 里排队的检索行 search_rows_waiting.body 改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        changed = run_sqlite_sql(
            db_path,
            "UPDATE search_rows_waiting SET body = ? WHERE seq = (SELECT MIN(seq) FROM search_rows_waiting)",
            (b"\xde\xadCORRUPT_SEARCH_WAITING_BODY",),
        )
        if changed == 0:
            run_sqlite_sql(
                db_path,
                "INSERT INTO search_rows_waiting(store, body) VALUES (?, ?)",
                ("local_store/local.db", b"\xde\xadCORRUPT_SEARCH_WAITING_BODY"),
            )

    _run_scenario(tmp_path, "s6d_search_waiting", _damage)


def test_6e_corrupt_telemetry_rounds_waiting_body(tmp_path: Path) -> None:
    """场景 6e：运行中把甲 runtime.db 里排队的模型明细 telemetry_rounds_waiting.body 改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        changed = run_sqlite_sql(
            db_path,
            "UPDATE telemetry_rounds_waiting SET body = ? WHERE seq = (SELECT MIN(seq) FROM telemetry_rounds_waiting)",
            (b"\xbe\xefCORRUPT_TELEMETRY_WAITING_BODY",),
        )
        if changed == 0:
            run_sqlite_sql(
                db_path,
                "INSERT INTO telemetry_rounds_waiting(task_id, body) VALUES (?, ?)",
                ("task-g175-corrupt", b"\xbe\xefCORRUPT_TELEMETRY_WAITING_BODY"),
            )

    _run_scenario(tmp_path, "s6e_telemetry_waiting", _damage)
