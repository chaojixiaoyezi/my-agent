"""g119: 引导去重、观察两类及两个投影小库迁入个人 runtime.db 的完整性、预算、崩溃、并发与 1208 回退验证。"""
from __future__ import annotations

import builtins
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import guidance_reply_obligations
from agent_py_agent.agent.conversation.guidance_pending_index import export_guidance_to_files
from agent_py_agent.agent.conversation.observation_index import (
    ObservationIndex,
    export_observations_to_files,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.agent.user_space import kept_files


def _owner_and_conv(tmp_path: Path, channel: str) -> tuple[Path, Path]:
    if channel == "local":
        owner = tmp_path / "home" / "owners" / "local" / "alice"
        conv = owner / "conversations"
    else:
        owner = tmp_path / "home" / "owners" / "providers" / "feishu" / "users" / "ou_feishu_119"
        conv = owner / "workspace" / "runtime" / "workspaces" / "ws_prod" / "conversations"
    owner.mkdir(parents=True, exist_ok=True)
    return owner, conv


def _assert_no_migrated_files_or_small_dbs(base: Path, conv_root: Path) -> None:
    forbidden_db_prefixes = (
        ".guidance-pending.sqlite3",
        f".{conv_root.name}-observations.sqlite3",
        "guidance_reply_obligations.sqlite3",
    )
    for item in base.rglob("*"):
        name = item.name
        for prefix in forbidden_db_prefixes:
            assert not name.startswith(prefix), f"retired small DB still present: {item}"
    for rel_dir in (
        "guidance_dedupe",
        "guidance_turn_index",
        "guidance_input_index",
        "guidance_submission_batches",
        "guidance_ack_batches",
        "guidance",
        "observations",
        ".guidance-dirty",
    ):
        folder = conv_root / rel_dir
        if folder.exists():
            leftovers = [p for p in folder.rglob("*") if p.is_file() or p.is_symlink()]
            assert leftovers == [], f"unexpected disk files under {folder}: {leftovers}"
    assert not (conv_root / ".guidance-delivered.jsonl").exists()
    assert not (conv_root / "guidance_delivered.json").exists()
    assert not (conv_root.parent / f".{conv_root.name}-observation-acks.jsonl").exists()
    assert not (conv_root / "observation_handled.json").exists()


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_guidance_and_observation_lifecycle_zero_files_and_small_dbs_both_channels(
    tmp_path: Path, channel: str
) -> None:
    owner, conv_root = _owner_and_conv(tmp_path, channel)
    try:
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": f"u-{channel}", "now": 100.0})
        tid = thread.thread_id

        # 1. 引导幂等写入、认领、提交、退回重试、确认消费与公开回复义务闭环
        req1 = {
            "target_type": "thread",
            "target_id": tid,
            "message": "第一条插话",
            "metadata": {
                "thread_id": tid,
                "kind": "active_turn_user_input",
                "expected_turn_id": "turn-1",
            },
        }
        g1 = store.guidance.append_once(req1, dedupe_key="dk-1")
        assert store.guidance.append_once(req1, dedupe_key="dk-1").guidance_id == g1.guidance_id
        g2 = store.guidance.append({"target_type": "thread", "target_id": tid, "message": "内部补充提示"})
        assert [e.guidance_id for e in store.guidance.pending("thread", tid)] == [
            g1.guidance_id,
            g2.guidance_id,
        ]

        assert store.guidance.claim_for_turn(g1, expected_turn_id="turn-1", attempt_id="att-1") is True
        submitted = store.guidance.submissions.mark_submitted(
            "turn-1", [g1], attempt_id="att-1", provider_call_id="call-1", now=110.0
        )
        assert submitted == (g1.guidance_id,)
        restored = store.guidance.submissions.restore_for_retry(
            "turn-1", [g1], attempt_id="att-1", provider_call_id="call-1"
        )
        assert restored == (g1.guidance_id,)
        assert store.guidance.receipt("dk-1").status == "reserved"

        store.guidance.submissions.mark_submitted(
            "turn-1", [g1], attempt_id="att-1", provider_call_id="call-2", now=112.0
        )
        consumed = store.guidance.acknowledgements.consume_submitted(
            "turn-1",
            [g1],
            provider_call_id="call-2",
            consuming_task_id="task-1",
            now=115.0,
        )
        assert consumed == (g1.guidance_id,)
        assert store.guidance.receipt("dk-1").status == "consumed"
        assert guidance_reply_obligations.pending(store.storage, tid, "task-1") == (g1.guidance_id,)
        guidance_reply_obligations.settle(store.storage, tid, "task-1", [g1.guidance_id])
        assert guidance_reply_obligations.pending(store.storage, tid, "task-1") == ()
        assert store.guidance.receipt("dk-1").reply_delivered is True

        # 普通无回执引导送达 + 取消回合拒绝未消费回执
        store.guidance.ledger.mark_delivered([g2.guidance_id], now=116.0)
        g3 = store.guidance.append_once(
            {
                "target_type": "thread",
                "target_id": tid,
                "message": "将被取消的插话",
                "metadata": {"thread_id": tid, "expected_turn_id": "turn-cancel"},
            },
            dedupe_key="dk-cancel",
        )
        settled = store.guidance.recovery.reject_pending("turn-cancel", reject_reserved=True)
        assert settled["rejected"] == 1
        assert store.guidance.receipt("dk-cancel").status == "rejected"
        assert store.guidance.pending("thread", tid) == []

        # 2. 观察事件一行一条、待处理分页、窗口查询与同事务确认
        o1, wake1 = store.wakes.append_observation(
            {
                "thread_id": tid,
                "requires_main_agent": True,
                "summary": "子任务一完成",
                "now": 200.0,
            },
            {
                "thread_id": tid,
                "reason": "subagent_done",
                "summary": "唤醒一",
                "now": 200.0,
            },
        )
        o2 = store.observations.append(
            {
                "thread_id": tid,
                "requires_main_agent": False,
                "summary": "普通记录观察",
                "now": 201.0,
            }
        )
        page, cur = store.observations.planning_pending_page(limit=16)
        assert cur is None and [e.observation_id for e in page] == [o1.observation_id]
        assert [e.observation_id for e in store.observations.unhandled_requiring_main(thread_id=tid)] == [
            o1.observation_id
        ]
        win_events, win_errs, coverage = store.observations.recent_window_report(tid, limit=16)
        assert win_errs == [] and coverage["status"] == "complete"
        assert [e.observation_id for e in win_events] == [o1.observation_id, o2.observation_id]

        acked_ids = store.observations.mark_handled_for_wake(wake1.wake_signal_id, now=210.0)
        assert acked_ids == [o1.observation_id]
        assert store.observations.planning_pending_page(limit=16) == ([], None)
        assert store.observations.unhandled_requiring_main() == []
        store.observations.mark_handled([o2.observation_id], now=211.0)
        assert store.observations.recent(tid, include_handled=False) == []

        # 3. 核对表内行数（1 条引导 = 1 行，1 条观察 = 1 行，ack 与观察 handled_at 同库一致）且磁盘 0 残留
        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection() as conn:
            g_rows = conn.execute(
                "SELECT guidance_id, status FROM conversation_guidance_entries ORDER BY seq ASC"
            ).fetchall()
            assert [(r[0], r[1]) for r in g_rows] == [
                (g1.guidance_id, "consumed"),
                (g2.guidance_id, "retired"),
                (g3.guidance_id, "rejected"),
            ]
            o_rows = conn.execute(
                "SELECT observation_id, handled_at FROM conversation_observations ORDER BY seq ASC"
            ).fetchall()
            ack_rows = dict(
                conn.execute(
                    "SELECT observation_id, handled_at FROM conversation_observation_acks"
                ).fetchall()
            )
            assert [(r[0], float(r[1])) for r in o_rows] == [
                (o1.observation_id, 210.0),
                (o2.observation_id, 211.0),
            ]
            assert ack_rows == {o1.observation_id: 210.0, o2.observation_id: 211.0}

        _assert_no_migrated_files_or_small_dbs(tmp_path, conv_root)
    finally:
        kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_empty_and_active_turn_sql_and_file_call_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    owner, conv_root = _owner_and_conv(tmp_path, channel)
    try:
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": f"u-budget-{channel}", "now": 10.0})
        tid = thread.thread_id
        # 触发首次建表与切换，测稳态每句话预算
        assert store.guidance.pending_report("thread", tid, limit=10) == ([], [])
        assert store.observations.planning_pending_page(limit=16) == ([], None)

        real_open = builtins.open
        real_os_open = os.open
        real_stat = os.stat
        real_lstat = os.lstat
        real_scandir = os.scandir

        file_calls: list[str] = []

        def wrap(label: str, fn):
            def _wrapped(*args, **kwargs):
                file_calls.append(label)
                return fn(*args, **kwargs)

            return _wrapped

        # A. 空回合（无引导、无观察）：同回合连接作用域内 SQL 查询 <= 1 次，提交 0 次，文件调用 0 次
        with sqlite_connection_scope(True):
            sql_statements: list[str] = []
            with kept_files._borrow_read_connection(owner, "user") as warm_read:
                warm_read.set_trace_callback(sql_statements.append)
            with kept_files.transaction(owner, scope="user", durable=False) as warm_write:
                pass
            del warm_write
            sql_statements.clear()
            file_calls.clear()

            with monkeypatch.context() as mp:
                mp.setattr(builtins, "open", wrap("open", real_open))
                mp.setattr(os, "open", wrap("os.open", real_os_open))
                mp.setattr(os, "stat", wrap("stat", real_stat))
                mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                mp.setattr(os, "scandir", wrap("scandir", real_scandir))

                for target_type, target_id in (
                    ("thread", tid),
                    ("request", "req-empty-1"),
                    ("agent_run", "run-empty-1"),
                    ("task", "task-empty-1"),
                ):
                    assert store.guidance.pending_report(target_type, target_id, limit=10) == ([], [])
                assert guidance_reply_obligations.pending(store.storage, tid, "task-empty-1") == ()
                assert store.guidance.recovery.reject_pending("turn-empty")["rejected"] == 0
                assert store.guidance.recovery.release_reserved("turn-empty")["released"] == 0
                assert store.observations.planning_pending_page(limit=16) == ([], None)
                assert store.observations.unhandled_requiring_main(limit=20, thread_id=tid) == []
                assert store.observations._index.maintenance()["coverage"] == "complete"

            with kept_files._borrow_read_connection(owner, "user") as clean_read:
                clean_read.set_trace_callback(None)

            selects = [s for s in sql_statements if s.lstrip().upper().startswith("SELECT")]
            commits = [s for s in sql_statements if s.lstrip().upper().startswith("COMMIT")]
            assert len(selects) <= 1, selects
            assert commits == [], commits
            assert file_calls == [], file_calls

        # B. 有引导消费 + 有观察确认：单次动作 Python 层文件调用 <= 10、提交 <= 1、新增文件 0
        g_act = store.guidance.append_once(
            {
                "target_type": "thread",
                "target_id": tid,
                "message": "活跃回合插话",
                "metadata": {
                    "thread_id": tid,
                    "kind": "active_turn_user_input",
                    "expected_turn_id": "turn-act",
                },
            },
            dedupe_key="dk-act",
        )
        assert store.guidance.claim_for_turn(g_act, expected_turn_id="turn-act", attempt_id="att-act")
        store.guidance.submissions.mark_submitted(
            "turn-act", [g_act], attempt_id="att-act", provider_call_id="call-act", now=50.0
        )
        obs_act = store.observations.append(
            {"thread_id": tid, "requires_main_agent": True, "summary": "待同事务确认观察", "now": 51.0}
        )

        with sqlite_connection_scope(True):
            tx_sql: list[str] = []
            with kept_files._borrow_read_connection(owner, "user"):
                pass
            with kept_files.transaction(owner, scope="user", durable=True) as wconn:
                wconn.set_trace_callback(tx_sql.append)
            tx_sql.clear()
            file_calls.clear()

            with monkeypatch.context() as mp:
                mp.setattr(builtins, "open", wrap("open", real_open))
                mp.setattr(os, "open", wrap("os.open", real_os_open))
                mp.setattr(os, "stat", wrap("stat", real_stat))
                mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                mp.setattr(os, "scandir", wrap("scandir", real_scandir))

                store.guidance.acknowledgements.consume_submitted(
                    "turn-act",
                    [g_act],
                    provider_call_id="call-act",
                    consuming_task_id="task-act",
                    now=52.0,
                )

            consume_commits = [s for s in tx_sql if s.lstrip().upper().startswith("COMMIT")]
            assert len(consume_commits) <= 1, tx_sql
            assert len(file_calls) <= 10, file_calls

            tx_sql.clear()
            file_calls.clear()
            with monkeypatch.context() as mp:
                mp.setattr(builtins, "open", wrap("open", real_open))
                mp.setattr(os, "open", wrap("os.open", real_os_open))
                mp.setattr(os, "stat", wrap("stat", real_stat))
                mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                mp.setattr(os, "scandir", wrap("scandir", real_scandir))

                store.observations.mark_handled([obs_act.observation_id], now=53.0)

            ack_commits = [s for s in tx_sql if s.lstrip().upper().startswith("COMMIT")]
            assert len(ack_commits) == 1, tx_sql
            assert len(file_calls) <= 10, file_calls
            with kept_files.transaction(owner, scope="user", durable=False) as wconn_clean:
                wconn_clean.set_trace_callback(None)

        _assert_no_migrated_files_or_small_dbs(tmp_path, conv_root)
    finally:
        kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("kill_stage", ["after_import", "after_marker", "before_unlink"])
def test_crash_mid_switch_and_mid_tx_recovery_no_loss_no_duplicates(
    tmp_path: Path, kill_stage: str
) -> None:
    owner, conv_root = _owner_and_conv(tmp_path, "local")
    # 在只读模式（不触发切换）下先准备一条真实线程，再手写旧 1208 磁盘文件和小库
    with kept_files.writable_process_scope(False):
        seed_store = ConversationStore(conv_root)
        tid = "thread_legacy_119"
        (conv_root / "threads").mkdir(parents=True, exist_ok=True)
        (conv_root / "threads" / f"{tid}.json").write_text(
            json.dumps({
                "thread_id": tid,
                "canonical_user_id": "u-crash",
                "channel": "chat",
                "created_at": 10.0,
                "updated_at": 10.0,
            }),
            encoding="utf-8",
        )
        storage = seed_store.storage

    # 旧引导队列 + 已送达日志 + 旧投影小库 + 旧回复义务小库
    qpath = storage.guidance_path("thread", tid)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    g_pending = {
        "guidance_id": "guid_leg_pending",
        "target_type": "thread",
        "target_id": tid,
        "message": "旧待处理引导",
        "created_at": 11.0,
        "delivered_at": 0.0,
        "metadata": {},
    }
    g_done = {
        "guidance_id": "guid_leg_done",
        "target_type": "thread",
        "target_id": tid,
        "message": "旧已送达引导",
        "created_at": 12.0,
        "delivered_at": 0.0,
        "metadata": {},
    }
    qpath.write_text(
        json.dumps(g_pending, ensure_ascii=False) + "\n" + json.dumps(g_done, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (qpath.parent / f"{qpath.name}.lock").write_bytes(b"")
    (conv_root / ".guidance-delivered.jsonl").write_text(
        json.dumps({"id": "guid_leg_done", "at": 15.0}) + "\n", encoding="utf-8"
    )
    (conv_root / ".guidance-pending.sqlite3").write_bytes(b"legacy-placeholder")
    (conv_root / ".guidance-dirty").mkdir(parents=True, exist_ok=True)
    (conv_root / ".guidance-dirty" / "d1.json").write_bytes(b"{}")
    with closing(sqlite3.connect(storage.guidance_reply_obligations_path)) as rconn, rconn:
        rconn.execute(
            "CREATE TABLE replies (input_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, "
            "task_id TEXT NOT NULL, dedupe_key TEXT NOT NULL, delivery_committed INTEGER NOT NULL DEFAULT 0)"
        )
        rconn.execute(
            "INSERT INTO replies VALUES ('guid_leg_done', ?, 'task-leg', 'dk-leg', 0)", (tid,)
        )

    # 旧观察分片（含 1 条坏行）+ 旧确认日志 + 旧观察投影小库
    opath = storage.observation_path(tid)
    opath.parent.mkdir(parents=True, exist_ok=True)
    o_pending = {
        "observation_id": "obs_leg_pending",
        "thread_id": tid,
        "event_type": "observation",
        "summary": "旧未处理观察",
        "requires_main_agent": True,
        "observed_at": 20.0,
        "handled_at": 0.0,
    }
    o_acked = {
        "observation_id": "obs_leg_acked",
        "thread_id": tid,
        "event_type": "observation",
        "summary": "旧已确认观察",
        "requires_main_agent": True,
        "observed_at": 21.0,
        "handled_at": 0.0,
    }
    opath.write_text(
        json.dumps(o_pending, ensure_ascii=False)
        + "\n{broken_json_line\n"
        + json.dumps(o_acked, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    (conv_root.parent / f".{conv_root.name}-observation-acks.jsonl").write_text(
        json.dumps({"id": "obs_leg_acked", "at": 25.0}) + "\n", encoding="utf-8"
    )
    (conv_root.parent / f".{conv_root.name}-observations.sqlite3").write_bytes(b"legacy-obs-db")

    repo_root = Path(__file__).resolve().parents[2]
    crash_script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files

conv_root = Path(sys.argv[1])
which = sys.argv[2]
stage = sys.argv[3]
with kept_files.writable_process_scope():
    store = ConversationStore(conv_root, initialize=False)
    if which == "guidance":
        store.guidance.ledger.pending_index().switch_to_runtime_db(
            _crash_hook=lambda s: os._exit(99) if s == stage else None
        )
    elif which == "obs":
        store.observations._index.switch_obs_to_runtime_db(
            _crash_hook=lambda s: os._exit(99) if s == stage else None
        )
    elif which == "tx_before_commit":
        with kept_files.transaction(conv_root.parent, scope="user", durable=True) as conn:
            conn.execute(
                "INSERT INTO conversation_observations(conv_scope, observation_id, thread_id, "
                "needs_main, observed_at, handled_at, wake_signal_id, is_corrupt, event_json) "
                "VALUES ('conversations', 'obs_uncommitted', ?, 1, 99.0, 0.0, '', 0, '{}')",
                (sys.argv[4],),
            )
            os._exit(99)
"""
    p_g = subprocess.run(
        [sys.executable, "-c", crash_script, str(conv_root), "guidance", kill_stage],
        cwd=repo_root,
        check=False,
    )
    assert p_g.returncode == 99

    p_o = subprocess.run(
        [sys.executable, "-c", crash_script, str(conv_root), "obs", kill_stage],
        cwd=repo_root,
        check=False,
    )
    assert p_o.returncode == 99

    # 提交前 kill -9：未提交行绝不能残留
    p_tx = subprocess.run(
        [sys.executable, "-c", crash_script, str(conv_root), "tx_before_commit", kill_stage, tid],
        cwd=repo_root,
        check=False,
    )
    assert p_tx.returncode == 99

    try:
        reopened = ConversationStore(conv_root)
        pend_g, g_errs = reopened.guidance.pending_report("thread", tid, limit=10)
        assert g_errs == [] and [e.guidance_id for e in pend_g] == ["guid_leg_pending"]
        all_g, _ = reopened.guidance.recent_report("thread", tid, limit=10, include_delivered=True)
        assert [(e.guidance_id, e.delivered_at) for e in all_g] == [
            ("guid_leg_pending", 0.0),
            ("guid_leg_done", 15.0),
        ]

        pend_o = reopened.observations.unhandled_requiring_main(thread_id=tid)
        assert [e.observation_id for e in pend_o] == ["obs_leg_pending"]
        rec_o, o_errs = reopened.observations.recent_report(tid, limit=10, include_handled=True)
        assert [(e.observation_id, e.handled_at) for e in rec_o] == [
            ("obs_leg_pending", 0.0),
            ("obs_leg_acked", 25.0),
        ]
        assert len(o_errs) == 1  # 坏行原样保留可报告，不静默吞错

        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM conversation_observations WHERE observation_id='obs_uncommitted'"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM conversation_guidance_replies WHERE input_id='guid_leg_done'"
                ).fetchone()[0]
                == 1
            )

        _assert_no_migrated_files_or_small_dbs(tmp_path, conv_root)
    finally:
        kept_files.close_connections(owner, scope="user")


def test_corrupt_runtime_db_salvage_preserves_guidance_and_observation_rows(tmp_path: Path) -> None:
    owner, conv_root = _owner_and_conv(tmp_path, "local")
    db_path = owner / "runtime.db"
    try:
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "u-salvage", "now": 10.0})
        tid = thread.thread_id
        g_item = store.guidance.append_once(
            {"target_type": "thread", "target_id": tid, "message": "抢救保留插话"},
            dedupe_key="dk-salvage",
        )
        o_item = store.observations.append(
            {"thread_id": tid, "requires_main_agent": True, "summary": "抢救保留观察", "now": 20.0}
        )
        store.observations.mark_handled([o_item.observation_id], now=30.0)
        kept_files.close_connections(owner, scope="user")

        raw_conn = sqlite3.connect(db_path)
        try:
            raw_conn.execute(
                "INSERT INTO tasks(task_id, owner_id, created_at, updated_at) "
                "VALUES ('t-salv','local/alice',1.0,1.0)"
            )
            raw_conn.commit()
            raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx_page = raw_conn.execute(
                "SELECT rootpage FROM sqlite_master "
                "WHERE type='index' AND tbl_name='tasks' AND rootpage > 0 LIMIT 1"
            ).fetchone()[0]
            page_size = raw_conn.execute("PRAGMA page_size").fetchone()[0]
        finally:
            raw_conn.close()

        blob = bytearray(db_path.read_bytes())
        offset = (int(idx_page) - 1) * int(page_size)
        blob[offset:offset + 64] = b"\xff" * 64
        db_path.write_bytes(bytes(blob))

        report = recover_runtime_database(db_path, expected_identity=runtime_db_identity(db_path))
        assert report["status"] in {"recovered", "healthy"}

        recovered_store = ConversationStore(conv_root)
        assert [e.guidance_id for e in recovered_store.guidance.pending("thread", tid)] == [
            g_item.guidance_id
        ]
        assert recovered_store.guidance.receipt("dk-salvage").entry.guidance_id == g_item.guidance_id
        rec_obs = recovered_store.observations.recent(tid, include_handled=True)
        assert [(e.observation_id, e.handled_at) for e in rec_obs] == [(o_item.observation_id, 30.0)]
    finally:
        kept_files.close_connections(owner, scope="user")


def test_rollback_export_1208_readback_and_reupgrade(tmp_path: Path) -> None:
    owner, conv_root = _owner_and_conv(tmp_path, "feishu")
    repo_root = Path(__file__).resolve().parents[2]
    src_1208 = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT", "")  # 旧版源码目录；没给时用本版的纯文件读法核对
    try:
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "u-1208", "now": 100.0})
        tid = thread.thread_id

        g_pending = store.guidance.append_once(
            {
                "target_type": "thread",
                "target_id": tid,
                "message": "导出给 1208 的待处理插话",
                "metadata": {"thread_id": tid, "expected_turn_id": "turn-p"},
            },
            dedupe_key="dk-1208-p",
        )
        g_consumed = store.guidance.append_once(
            {
                "target_type": "thread",
                "target_id": tid,
                "message": "导出给 1208 的已消费插话",
                "metadata": {
                    "thread_id": tid,
                    "kind": "active_turn_user_input",
                    "expected_turn_id": "turn-c",
                },
            },
            dedupe_key="dk-1208-c",
        )
        assert store.guidance.claim_for_turn(g_consumed, expected_turn_id="turn-c", attempt_id="att-c")
        store.guidance.submissions.mark_submitted(
            "turn-c", [g_consumed], attempt_id="att-c", provider_call_id="call-c", now=105.0
        )
        store.guidance.acknowledgements.consume_submitted(
            "turn-c",
            [g_consumed],
            provider_call_id="call-c",
            consuming_task_id="task-1208",
            now=106.0,
        )

        o_pending = store.observations.append(
            {"thread_id": tid, "requires_main_agent": True, "summary": "导出未处理观察", "now": 110.0}
        )
        o_handled = store.observations.append(
            {"thread_id": tid, "requires_main_agent": True, "summary": "导出已处理观察", "now": 111.0}
        )
        store.observations.mark_handled([o_handled.observation_id], now=112.0)
        _assert_no_migrated_files_or_small_dbs(tmp_path, conv_root)

        # 执行回退导出：线程/通用小文件 + 引导表 + 观察表全部还原为 1208 磁盘格式并清空库行
        export_guidance_to_files(owner)
        export_observations_to_files(owner)
        kept_files.export_all(owner, scope="user")
        kept_files.close_connections(owner, scope="user")

        # 核对 runtime.db 已删净本组表行与启用标记，且 1208 原始路径与字节全部落盘存在
        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM kept_files").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM kept_families").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversation_guidance_entries").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversation_guidance_delivered").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversation_guidance_replies").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversation_observations").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM conversation_observation_acks").fetchone()[0] == 0

        assert store.storage.guidance_path("thread", tid).is_file()
        assert store.storage.guidance_dedupe_path("dk-1208-p").is_file()
        assert store.storage.guidance_dedupe_path("dk-1208-c").is_file()
        assert (conv_root / ".guidance-delivered.jsonl").is_file()
        assert store.storage.guidance_reply_obligations_path.is_file()
        assert store.storage.observation_path(tid).is_file()
        assert (conv_root.parent / f".{conv_root.name}-observation-acks.jsonl").is_file()

        # 用 1208 原文件读法（挂载了 1208src 时直载 1208src，未挂载测试机上走未切换纯文件读路径）读回并追加新记录
        readback_1208 = """
import json, sys
from pathlib import Path

if sys.argv[3]:
    sys.path.insert(0, sys.argv[3])
    import agent_py_agent
    assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path(sys.argv[3]).resolve())
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation import guidance_reply_obligations
    ctx = None
else:
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation import guidance_reply_obligations
    from agent_py_agent.agent.user_space import kept_files
    ctx = kept_files.writable_process_scope(False)
    ctx.__enter__()

try:
    conv_root = Path(sys.argv[1])
    tid = sys.argv[2]
    store = ConversationStore(conv_root)
    pend_g = [e.guidance_id for e in store.guidance.pending("thread", tid)]
    all_g = [(e.guidance_id, e.delivered_at) for e in store.guidance.recent("thread", tid, include_delivered=True)]
    replies = list(guidance_reply_obligations.pending(store.storage, tid, "task-1208"))
    pend_o = [e.observation_id for e in store.observations.unhandled_requiring_main(thread_id=tid)]
    all_o = [(e.observation_id, e.handled_at) for e in store.observations.recent(tid, include_handled=True)]

    g_new = store.guidance.append({"target_type": "thread", "target_id": tid, "message": "1208 期间新写引导"})
    o_new = store.observations.append({"thread_id": tid, "requires_main_agent": True, "summary": "1208 期间新写观察", "now": 200.0})

    print(json.dumps({
        "pend_g": pend_g,
        "all_g": all_g,
        "replies": replies,
        "pend_o": pend_o,
        "all_o": all_o,
        "g_new": g_new.guidance_id,
        "o_new": o_new.observation_id,
    }))
finally:
    if ctx is not None:
        ctx.__exit__(None, None, None)
"""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                readback_1208,
                str(conv_root),
                tid,
                src_1208,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[-3000:]
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["pend_g"] == [g_pending.guidance_id]
        assert out["all_g"] == [[g_pending.guidance_id, 0.0], [g_consumed.guidance_id, 106.0]]
        assert out["replies"] == [g_consumed.guidance_id]
        assert out["pend_o"] == [o_pending.observation_id]
        assert out["all_o"] == [[o_pending.observation_id, 0.0], [o_handled.observation_id, 112.0]]

        # 再升级：当前版本自动把 1208 期间落盘的文件与新增记录重新接进 runtime.db 并删净旧文件与小库
        reupgraded = ConversationStore(conv_root)
        assert [e.guidance_id for e in reupgraded.guidance.pending("thread", tid)] == [
            g_pending.guidance_id,
            out["g_new"],
        ]
        assert guidance_reply_obligations.pending(reupgraded.storage, tid, "task-1208") == (
            g_consumed.guidance_id,
        )
        assert [e.observation_id for e in reupgraded.observations.unhandled_requiring_main(thread_id=tid)] == [
            o_pending.observation_id,
            out["o_new"],
        ]
        _assert_no_migrated_files_or_small_dbs(tmp_path, conv_root)
    finally:
        kept_files.close_connections(owner, scope="user")


def test_two_processes_concurrent_receipt_modify_readonly_and_wake_reconcile(
    tmp_path: Path,
) -> None:
    # 1. 只读进程读未标记旧目录：不建 runtime.db、不删旧文件
    ro_owner = tmp_path / "ro_home" / "owners" / "local" / "bob"
    ro_conv = ro_owner / "conversations"
    with kept_files.writable_process_scope(False):
        ro_store = ConversationStore(ro_conv, initialize=False)
        qfile = ro_store.storage.guidance_path("thread", "t-ro")
        qfile.parent.mkdir(parents=True, exist_ok=True)
        qfile.write_text(
            json.dumps({
                "guidance_id": "g-ro-1",
                "target_type": "thread",
                "target_id": "t-ro",
                "message": "只读旧引导",
                "created_at": 1.0,
                "delivered_at": 0.0,
                "metadata": {},
            })
            + "\n",
            encoding="utf-8",
        )
        ofile = ro_store.storage.observation_path("t-ro")
        ofile.parent.mkdir(parents=True, exist_ok=True)
        ofile.write_text(
            json.dumps({
                "observation_id": "o-ro-1",
                "thread_id": "t-ro",
                "event_type": "observation",
                "summary": "只读旧观察",
                "requires_main_agent": True,
                "observed_at": 2.0,
                "handled_at": 0.0,
            })
            + "\n",
            encoding="utf-8",
        )
        assert [e.guidance_id for e in ro_store.guidance.pending("thread", "t-ro")] == ["g-ro-1"]
        assert [e.observation_id for e in ro_store.observations.recent("t-ro")] == ["o-ro-1"]
        assert qfile.is_file() and ofile.is_file()
        assert not (ro_owner / "runtime.db").exists()

    # 2. 两进程同时改同一条引导回执：乐观版本校验使后写者得到 BlockingIOError，胜出状态不损坏
    owner, conv_root = _owner_and_conv(tmp_path, "local")
    repo_root = Path(__file__).resolve().parents[2]
    try:
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "u-race", "now": 10.0})
        tid = thread.thread_id
        entry = store.guidance.append_once(
            {"target_type": "thread", "target_id": tid, "message": "并发竞争回执"},
            dedupe_key="dk-race",
        )
        rpath = store.storage.guidance_dedupe_path("dk-race")
        ledger = store.guidance.ledger

        with ledger.receipt_guard(rpath):
            stale_receipt = ledger.read_receipt(rpath)
            assert stale_receipt is not None and stale_receipt.status == "pending"

            sub_script = """
import sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files

conv_root = Path(sys.argv[1])
with kept_files.writable_process_scope():
    s = ConversationStore(conv_root, initialize=False)
    updated = s.guidance.mark_status("dk-race", "rejected")
    assert updated.status == "rejected"
kept_files.close_connections(conv_root.parent, scope="user")
"""
            proc = subprocess.run(
                [sys.executable, "-c", sub_script, str(conv_root)],
                cwd=repo_root,
                check=False,
            )
            assert proc.returncode == 0

            stale_payload = stale_receipt.to_dict()
            stale_payload["status"] = "consumed"
            with pytest.raises(BlockingIOError):
                ledger.write_receipt(rpath, stale_payload, writer=write_json_file_atomic)

        winner = store.guidance.receipt("dk-race")
        assert winner is not None and winner.status == "rejected"
        assert winner.entry.guidance_id == entry.guidance_id

        # 3. 唤醒关联观察经旧文件口写入后，观察查询自动纳管入 runtime.db 并删净磁盘分片
        linked_obs, signal = store.wakes.append_observation(
            {
                "thread_id": tid,
                "summary": "唤醒联动观察正文",
                "requires_main_agent": True,
                "now": 50.0,
            },
            {
                "thread_id": tid,
                "reason": "subagent_done",
                "summary": "唤醒带观察",
                "now": 50.0,
            },
        )
        page, _ = store.observations.planning_pending_page(limit=16)
        assert len(page) == 1 and page[0].observation_id == linked_obs.observation_id
        assert page[0].wake_signal_id == signal.wake_signal_id
        assert not store.storage.observation_path(tid).exists()
    finally:
        kept_files.close_connections(owner, scope="user")
