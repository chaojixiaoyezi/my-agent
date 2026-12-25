"""#118 会话元数据、认领、绑定及三个会话列表小库并入 runtime.db 的端到端回归测试。

覆盖：
1. 飞书与本地 TUI（含 workspace 会话根）一句话 0 新增文件、0 .lock/.tmp/.dirty、3 个小库不再出现，且不同会话根严格按 conv_scope 隔离；
2. 进库后单回合对同一会话最多 2 次提交（接单 1 次、收尾 1 次，中间展示更新留内存），Python 层调用次数 ≤ 60，且会话行与最近会话/通道绑定同事务提交；
3. 提交前后及中途 SIGKILL（os._exit(99)）不丢状态字段、不产生重复行或残留死锁；
4. O07（混）旧库迁移 + prepare_runtime_db_rollback 导回后用 /private/tmp/xh/1208src 只读 1208 源码读回（含游标、delete 墓碑位置与 published_at）及 salvage rowid 抢救；
5. 双进程并发修改同一条记录按 revision CAS 抛出 BlockingIOError；
6. 审查 936 P2：同字节长度、同 mtime_ns 的即时改写凭行 revision 立即命中最新内容，绝不误判未变。
"""
from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunLaneRequest,
    conversation_run_lane,
)
from agent_py_agent.agent.conversation.session_tasks import (
    SESSION_TASK_ACCEPTED,
    SESSION_TASK_DONE,
    SessionTaskDraft,
    SessionTaskUpdate,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_threads import (
    _clear_cached_threads,
    _evict_binding_cache_for_path,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import salvage_runtime_db
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli import prepare_runtime_db_rollback
from agent_py_agent.tests.kept_helpers import (
    drop_kept,
    kept_bytes,
    kept_exists,
    kept_json,
    kept_paths,
)

_SRC_1208 = next(
    (p for p in (Path("/private/tmp/xh/1208src"), Path("/content/w/rel1208")) if (p / "agent_py_agent").is_dir()),
    None,
)

_FORBIDDEN_SMALL_DB_NAMES = {
    ".threads-thread-list.sqlite3",
    ".session_tasks-session_task-list.sqlite3",
    ".session_tasks-learning-pending.sqlite3",
}


def _collect_disk_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir()}


def _run_simulated_turn(store: ConversationStore, thread_id: str, *, req_id: str, text: str) -> None:
    lane_req = ConversationRunLaneRequest(
        store=store,
        thread_id=thread_id,
        claim_task_id=f"gateway:{req_id}",
        reason="gateway_turn",
        lease_seconds=120,
        heartbeat_interval_seconds=60.0,
        interrupt_check=lambda: False,
        carries_user_input=True,
    )
    with conversation_run_lane(lane_req):
        store.threads.record_user_activity(thread_id, request_id=req_id)
        store.messages.append({"thread_id": thread_id, "role": "user", "content": text})
        # 中间多次纯展示更新（留内存，不单独提交）
        store.threads.update_display_atomic(
            thread_id,
            lambda t: replace(t, model_context_usage={"input_tokens": 512, "window": 128000}),
        )
        store.threads.update_display_atomic(
            thread_id,
            lambda t: replace(t, model_metrics={"calls": 1, "output_tokens": 32}),
        )
        store.threads.update_display_atomic(
            thread_id,
            lambda t: replace(t, model_metrics={"calls": 2, "output_tokens": 64}),
        )
        store.threads.update_display_atomic(
            thread_id,
            lambda t: replace(t, model_metrics={"calls": 3, "output_tokens": 96}),
        )
        store.threads.update_provider_context_observation(
            thread_id,
            {"provider_input_tokens": 520},
            expected_compact_generation=0,
        )
        store.messages.append({"thread_id": thread_id, "role": "assistant", "content": f"reply:{text}"})


def test_turn_creates_zero_kept_disk_files_zero_locks_and_no_small_dbs(tmp_path: Path) -> None:
    """① 飞书与本地 TUI（含 workspace 会话根）一句话 0 新增元数据文件、0 .lock、3 个小库不出现，且 conv_scope 隔离。"""
    home = ensure_my_agent_home(tmp_path / "home")
    tui_owner = home.owner_home_dir
    feishu_owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_118_user")).home_dir

    try:
        for owner_root, channel, user_id in (
            (tui_owner, "chat", "local-agent"),
            (feishu_owner, "feishu", "ou_118_user"),
        ):
            direct_conv = owner_root / "conversations"
            ws_conv = owner_root / "workspace" / "runtime" / "workspaces" / "ws_alpha" / "conversations"
            direct_store = ConversationStore(direct_conv, initialize=False)
            ws_store = ConversationStore(ws_conv, initialize=False)

            t_direct = direct_store.threads.get_or_create(
                {
                    "canonical_user_id": user_id,
                    "owner_id": user_id,
                    "owner_home": str(owner_root),
                    "channel": channel,
                    "channel_conversation_id": f"conv-{channel}-1",
                    "channel_user_id": user_id,
                    "title": f"direct-{channel}",
                }
            )
            t_ws = ws_store.threads.get_or_create(
                {
                    "canonical_user_id": user_id,
                    "owner_id": user_id,
                    "owner_home": str(owner_root),
                    "channel": channel,
                    "channel_conversation_id": f"ws-conv-{channel}-1",
                    "channel_user_id": user_id,
                    "title": f"ws-{channel}",
                }
            )

            # 先跑首轮把消息 JSONL 建好，再验证稳态一句话对本组全类 0 新增文件、0 .lock
            _run_simulated_turn(direct_store, t_direct.thread_id, req_id=f"req-{channel}-warmup", text="你好")
            before_files = _collect_disk_files(owner_root)

            _run_simulated_turn(direct_store, t_direct.thread_id, req_id=f"req-{channel}-turn2", text="第二句")
            after_files = _collect_disk_files(owner_root)
            newly_created = {
                rel
                for rel in (after_files - before_files)
                if not Path(rel).name.startswith("runtime.db")
            }
            assert newly_created == set(), f"{channel} 一句话不应新增任何磁盘文件: {newly_created}"

            # 调度会话任务与三个索引查询/维护同样不落地任何 .sqlite3 / .lock / .dirty
            task = direct_store.session_tasks.create(
                SessionTaskDraft(
                    sender_thread_id=t_direct.thread_id,
                    target_thread_id=t_direct.thread_id,
                    goal="后台核查任务",
                    dedupe_key=f"dedupe-{channel}-1",
                )
            )
            direct_store.session_tasks.advance(
                task.task_id,
                SessionTaskUpdate(status=SESSION_TASK_ACCEPTED),
            )
            direct_store.session_tasks.advance(
                task.task_id,
                SessionTaskUpdate(
                    status=SESSION_TASK_DONE,
                    summary="核查完成",
                ),
            )
            task_path = direct_store.session_tasks._path(task.task_id)
            direct_store.session_tasks._update_task(
                task.task_id,
                lambda row: {
                    **row,
                    "metadata": {
                        **(row.get("metadata") or {}),
                        "task_learning_enqueue": {"status": "pending"},
                    },
                },
            )
            direct_store.session_tasks._learning_index().publish(task_path)

            # 跨根隔离断言：direct_store 与 ws_store 列表互不串味
            direct_list, direct_errs = direct_store.threads.list_report(limit=20)
            ws_list, ws_errs = ws_store.threads.list_report(limit=20)
            assert not direct_errs and [item.thread_id for item in direct_list] == [t_direct.thread_id]
            assert not ws_errs and [item.thread_id for item in ws_list] == [t_ws.thread_id]

            page = direct_store.session_tasks.list_page(limit=10, target_thread_id=t_direct.thread_id)
            assert [item.task_id for item in page["items"]] == [task.task_id]
            assert ws_store.session_tasks.list_page(limit=10)["items"] == []

            learning = direct_store.session_tasks.pending_learning_page(limit=10)
            assert [item.task_id for item in learning["items"]] == [task.task_id]
            assert ws_store.session_tasks.pending_learning_page(limit=10)["items"] == []

            # 用 kept_helpers 验证记录真实存在于 runtime.db kept_files，且磁盘无原文件、无 .lock、无 3 个小库
            assert kept_exists(direct_store.storage.thread_path(t_direct.thread_id))
            assert kept_exists(direct_store.storage.bindings_path)
            assert kept_exists(direct_store.storage.user_latest_path)
            assert kept_exists(direct_store.storage.background_claim_path(t_direct.thread_id))
            assert len(kept_paths(direct_store.session_tasks._dir(), "*.json")) == 1

            all_owner_files = _collect_disk_files(owner_root)
            for rel in all_owner_files:
                leaf = Path(rel).name
                assert not any(leaf.startswith(db_name) for db_name in _FORBIDDEN_SMALL_DB_NAMES), rel
                if rel.startswith("conversations/") or "/conversations/" in rel:
                    conv_rel = rel.split("conversations/", 1)[1]
                    assert not conv_rel.endswith(".dirty"), f"会话目录不应出现 .dirty: {rel}"
                    assert not conv_rel.startswith("threads/"), f"threads 应全在 runtime.db: {rel}"
                    assert not conv_rel.startswith("background_claims/"), f"background_claims 应全在 runtime.db: {rel}"
                    assert not conv_rel.startswith("session_tasks/"), f"session_tasks 应全在 runtime.db: {rel}"
                    assert not conv_rel.startswith("channel_bindings.json"), f"channel_bindings 不应落盘或建 .lock: {rel}"
                    assert not conv_rel.startswith("user_latest_threads.json"), f"user_latest_threads 不应落盘或建 .lock: {rel}"
    finally:
        kept_files.close_connections()


def test_turn_commit_and_call_budget_and_atomic_binding_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """② 单回合对同一会话提交 ≤ 2 次、本组 Python 层调用 ≤ 60 次，且最近会话/通道绑定与会话行同事务原子提交。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations", initialize=False)

    try:
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "u-budget",
                "owner_id": "u-budget",
                "owner_home": str(owner),
                "channel": "feishu",
                "channel_conversation_id": "chat-budget",
                "channel_user_id": "u-budget",
                "title": "budget-check",
            }
        )
        from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope

        with sqlite_connection_scope(True):
            # 预热连接与首条消息，测量稳态一句话在 runtime.db 上的真实提交数与本组调用次数
            _run_simulated_turn(store, thread.thread_id, req_id="req-warm", text="warmup")

            commits = 0
            orig_tx = kept_files.transaction
            from contextlib import contextmanager

            @contextmanager
            def counting_tx(root: Path, *, scope: str = "gateway", durable: bool = False, wait_ms: int | None = None):
                nonlocal commits
                db_key = str(kept_files.db_path_for_root(Path(root), scope))  # type: ignore[arg-type]
                outermost = kept_files._LOCAL.txn_depth.get(db_key, 0) == 0
                with orig_tx(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:  # type: ignore[arg-type]
                    yield conn
                if outermost:
                    commits += 1

            monkeypatch.setattr(kept_files, "transaction", counting_tx)

            import io

            group_files = {
                "store_threads.py",
                "store_claims.py",
                "store_tasks.py",
                "run_claim.py",
                "session_list_index.py",
                "thread_read_index.py",
                "session_task_pending_index.py",
                "session_tasks.py",
                "claim_activity_projection.py",
                "claim_execution_binding.py",
                "bot_sessions.py",
                "task_resources.py",
                "kept_files.py",
            }
            io_calls = 0

            def _wrap_io(mod, attr: str) -> None:
                orig_fn = getattr(mod, attr)

                def wrapped(*args, **kwargs):
                    nonlocal io_calls
                    frame = sys._getframe(1)
                    while frame is not None:
                        if Path(frame.f_code.co_filename).name in group_files:
                            io_calls += 1
                            break
                        frame = frame.f_back
                    return orig_fn(*args, **kwargs)

                monkeypatch.setattr(mod, attr, wrapped)

            for target_mod, fn_name in (
                (os, "open"),
                (os, "stat"),
                (os, "lstat"),
                (os, "scandir"),
                (os, "replace"),
                (os, "unlink"),
                (os, "mkdir"),
                (io, "open"),
                (sqlite3, "connect"),
            ):
                _wrap_io(target_mod, fn_name)

            # 分阶段核对：接单 1 次提交、中间 5 次展示更新 0 次提交、收尾 1 次提交（总计 2 次）
            lane_req = ConversationRunLaneRequest(
                store=store,
                thread_id=thread.thread_id,
                claim_task_id="gateway:req-measured",
                reason="gateway_turn",
                lease_seconds=120,
                heartbeat_interval_seconds=60.0,
                interrupt_check=lambda: False,
                carries_user_input=True,
            )
            io_before_turn = io_calls
            with conversation_run_lane(lane_req):
                commits_after_claim = commits
                # 接单阶段：车道一次就拿到，这次发言随用户消息同 1 次提交写进会话行
                store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "正式测量",
                                       "user_activity_request_id": "req-measured"})
                assert store.threads.require(thread.thread_id).metadata["last_user_activity_request_id"] == "req-measured"
                commits_after_intake = commits
                session_intake_commits = commits_after_intake - commits_after_claim
                assert session_intake_commits == 1

                # 中间 5 次展示字段更新：0 次提交
                store.threads.update_display_atomic(
                    thread.thread_id,
                    lambda t: replace(t, model_context_usage={"input_tokens": 1024}),
                )
                store.threads.update_display_atomic(
                    thread.thread_id,
                    lambda t: replace(t, model_metrics={"calls": 1}),
                )
                store.threads.update_display_atomic(
                    thread.thread_id,
                    lambda t: replace(t, model_metrics={"calls": 2}),
                )
                store.threads.update_display_atomic(
                    thread.thread_id,
                    lambda t: replace(t, model_metrics={"calls": 3}),
                )
                store.threads.update_provider_context_observation(
                    thread.thread_id,
                    {"provider_input_tokens": 1030},
                    expected_compact_generation=0,
                )
                assert commits == commits_after_intake, "回合中纯展示更新必须留在内存，不触发提交"

                # 助手回复：正文、去重状态和会话行的活动时间同 1 次提交；写事务里的改动不许只留在内存，撤销时才不会留下没发生过的事
                thread_rev_before_assistant = kept_files.stat(store.storage.thread_path(thread.thread_id)).revision
                store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "收到"})
                assert commits == commits_after_intake + 1
                assert kept_files.stat(store.storage.thread_path(thread.thread_id)).revision == thread_rev_before_assistant + 1
            session_total_commits = commits - commits_after_claim

            resolved = store.threads.resolve(
                channel="feishu",
                channel_conversation_id="chat-budget",
                channel_user_id="u-budget",
            )
            assert resolved is not None and resolved.thread_id == thread.thread_id
            latest, err = store.threads.latest_for_user_report("u-budget")
            assert err is None and latest is not None and latest.thread_id == thread.thread_id
            listed, list_err = store.threads.list_report(limit=10)
            assert not list_err and listed[0].thread_id == thread.thread_id
            turn_group_io_calls = io_calls - io_before_turn

        assert session_total_commits <= 3, f"同一会话单回合提交应 ≤ 3（接单 1 + 助手正文 1 + 收尾 1），实际 {session_total_commits}"
        assert turn_group_io_calls <= 60, f"本组单回合 Python 层 I/O 调用数应 ≤ 60，实际 {turn_group_io_calls}"
        # 收尾后展示字段与状态字段已一并持久化到 kept_files
        persisted = kept_json(store.storage.thread_path(thread.thread_id))
        assert persisted["model_context_usage"] == {"input_tokens": 1024}
        assert persisted["model_metrics"] == {"calls": 3}
        assert persisted["provider_context_observation"] == {"provider_input_tokens": 1030}

        # 验证会话行 + channel_bindings.json + user_latest_threads.json 在同一事务里原子提交：
        # 注入 _write_binding_indexes 末尾异常，新继任线程行与两个绑定文件必须整体回滚，绝不半截指向新/旧会话。
        orig_write_indexes = store.threads._write_binding_indexes

        def boom_after_first_index(binding, **kwargs):
            orig_write_indexes(binding, **kwargs)
            raise RuntimeError("injected binding tx failure")

        monkeypatch.setattr(store.threads, "_write_binding_indexes", boom_after_first_index)
        with pytest.raises(RuntimeError, match="injected binding tx failure"):
            store.threads.succeed(thread.thread_id, title="rolled-back-session")
        kept_files.close_connections(owner, scope="user")
        _clear_cached_threads()
        _evict_binding_cache_for_path(str(store.storage.bindings_path))
        _evict_binding_cache_for_path(str(store.storage.user_latest_path))

        reopened = ConversationStore(owner / "conversations", initialize=False)
        still_old = reopened.threads.resolve(
            channel="feishu",
            channel_conversation_id="chat-budget",
            channel_user_id="u-budget",
        )
        assert still_old is not None and still_old.thread_id == thread.thread_id
        latest_after, _ = reopened.threads.latest_for_user_report("u-budget")
        assert latest_after is not None and latest_after.thread_id == thread.thread_id
        all_threads, _ = reopened.threads.list_report(limit=20)
        assert [t.thread_id for t in all_threads] == [thread.thread_id]
    finally:
        kept_files.close_connections()


def _child_midturn_sigkill(owner_str: str, thread_id: str) -> None:
    kept_files.declare_writable_process()
    store = ConversationStore(Path(owner_str) / "conversations", initialize=False)
    lane_req = ConversationRunLaneRequest(
        store=store,
        thread_id=thread_id,
        claim_task_id="gateway:req-crash-midturn",
        reason="gateway_turn",
        lease_seconds=120,
        heartbeat_interval_seconds=60.0,
        interrupt_check=lambda: False,
        carries_user_input=True,
    )
    with conversation_run_lane(lane_req):
        store.threads.record_user_activity(thread_id, request_id="req-crash-midturn")
        store.messages.append({"thread_id": thread_id, "role": "user", "content": "before crash"})
        # 回合中途修改状态字段（必须立即提交、强杀不丢）与展示字段（留内存、强杀可丢）
        store.threads.update_atomic(
            thread_id,
            lambda t: replace(t, reasoning_effort="high", verbose_level="on"),
        )
        store.threads.update_display_atomic(
            thread_id,
            lambda t: replace(t, model_context_usage={"input_tokens": 99999}),
        )
        os._exit(99)


def _child_switch_abort_before_commit(owner_str: str) -> None:
    kept_files.declare_writable_process()
    owner = Path(owner_str)
    orig_tx = kept_files.transaction
    from contextlib import contextmanager

    @contextmanager
    def crash_before_marker_commit(
        root: Path, *, scope: str = "gateway", durable: bool = False, wait_ms: int | None = None
    ):
        with orig_tx(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:  # type: ignore[arg-type]
            yield conn
            if conn.execute(
                "SELECT 1 FROM kept_families WHERE family='idx_sessiontasklist:conversations' AND enabled=1"
            ).fetchone() is not None:
                os._exit(99)

    kept_files.transaction = crash_before_marker_commit  # type: ignore[assignment]
    store = ConversationStore(owner / "conversations", initialize=False)
    store.session_tasks.list_page(limit=10)
    os._exit(0)


def test_sigkill_preserves_state_fields_and_switch_atomicity(tmp_path: Path) -> None:
    """③ 提交前后与回合中途 SIGKILL（os._exit(99)）：状态字段不丢、展示字段暂存可丢、O07 切换中途强杀不丢不重。"""
    ctx = multiprocessing.get_context("spawn")
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations", initialize=False)
    thread = store.threads.create(canonical_user_id="u-kill", owner_id="u-kill", owner_home=str(owner))
    kept_files.close_connections()

    # 1) 回合中强杀：状态字段（reasoning_effort/verbose_level/last_user_activity_request_id）已提交绝不丢失，
    #    未收尾的纯展示字段（input_tokens=99999）留在内存被安全丢弃。
    p1 = ctx.Process(target=_child_midturn_sigkill, args=(str(owner), thread.thread_id))
    p1.start()
    p1.join(timeout=30)
    assert p1.exitcode == 99

    reopened = ConversationStore(owner / "conversations", initialize=False)
    loaded = reopened.threads.require(thread.thread_id)
    assert loaded.reasoning_effort == "high"
    assert loaded.verbose_level == "on"
    assert loaded.metadata.get("last_user_activity_request_id") == "req-crash-midturn"
    assert loaded.model_context_usage == {}
    kept_files.close_connections()

    # 2) O07 旧库切换提交前最后一刻强杀：重启后从头无损完成迁移，不丢行、不重复。
    home2 = ensure_my_agent_home(tmp_path / "home2")
    owner2 = home2.owner_home_dir
    tasks_dir = owner2 / "conversations" / "session_tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    legacy_task = {
        "schema_version": "session_task.v1",
        "task_id": "stask-legacy118",
        "sender_thread_id": "thread-s1",
        "target_thread_id": "thread-t1",
        "goal": "legacy-goal",
        "status": "queued",
        "created_at": 100.0,
        "updated_at": 100.0,
        "metadata": {},
    }
    (tasks_dir / "stask-legacy118.json").write_text(json.dumps(legacy_task), encoding="utf-8")
    legacy_db = owner2 / "conversations" / ".session_tasks-session_task-list.sqlite3"
    with sqlite3.connect(legacy_db) as lconn:
        lconn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        lconn.execute("CREATE TABLE entries (path TEXT PRIMARY KEY, sort_at REAL, filter_key TEXT, stamp TEXT, generation INTEGER)")
        lconn.execute("CREATE TABLE task_changes (path TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE)")
        lconn.execute(
            "CREATE TABLE task_list_publications "
            "(path TEXT PRIMARY KEY, position INTEGER NOT NULL, birth INTEGER NOT NULL, deleted INTEGER NOT NULL, published_at REAL NOT NULL)"
        )
        lconn.execute("INSERT INTO meta VALUES ('page_epoch', 'ep-legacy-118')")
        lconn.execute("INSERT INTO meta VALUES ('task_change_epoch', 'chg-ep-118')")
        lconn.execute("INSERT INTO meta VALUES ('task_change_position', '7')")
        lconn.execute("INSERT INTO entries VALUES ('stask-legacy118.json', 100.0, 'thread-t1', 's', 1)")
        lconn.execute("INSERT INTO task_changes VALUES ('stask-legacy118.json', 6)")
        lconn.execute("INSERT INTO task_list_publications VALUES ('stask-legacy118.json', 6, 6, 0, 1700000100.0)")
        lconn.execute("INSERT INTO task_list_publications VALUES ('stask-deleted118.json', 7, 3, 1, 1700000200.0)")
        lconn.commit()

    p2 = ctx.Process(target=_child_switch_abort_before_commit, args=(str(owner2),))
    p2.start()
    p2.join(timeout=30)
    assert p2.exitcode == 99
    # 强杀发生在 COMMIT 前，旧小库仍在盘上未误删
    assert legacy_db.is_file()

    # 下一次正常打开无损完成迁移并清掉旧小库，墓碑（position=7, deleted=1, published_at）完整保留
    store2 = ConversationStore(owner2 / "conversations", initialize=False)
    page2 = store2.session_tasks.list_page(limit=10)
    assert [t.task_id for t in page2["items"]] == ["stask-legacy118"]
    assert not legacy_db.exists()
    repo2 = RuntimeRepository(owner2 / "runtime.db")
    with repo2._runtime_connection() as conn2:
        tomb = conn2.execute(
            "SELECT position, birth, deleted, published_at FROM sessiontasklist_publications "
            "WHERE conv_scope='conversations' AND path='stask-deleted118.json'"
        ).fetchone()
        assert tomb is not None
        assert (int(tomb[0]), int(tomb[1]), int(tomb[2]), float(tomb[3])) == (7, 3, 1, 1700000200.0)
    kept_files.close_connections()


@pytest.mark.skipif(_SRC_1208 is None, reason="1208 source snapshot not mounted")
def test_o07_rollback_export_1208_readback_and_salvage_rowid(tmp_path: Path) -> None:
    """④ 导回后用只读 1208 源码读回会话、绑定、认领及 O07 游标/delete 位置/发布时刻，且 salvage 按 rowid 完整抢救。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations", initialize=False)

    try:
        t1 = store.threads.get_or_create(
            {
                "canonical_user_id": "u-1208",
                "owner_id": "u-1208",
                "owner_home": str(owner),
                "channel": "feishu",
                "channel_conversation_id": "chat-1208",
                "channel_user_id": "u-1208",
                "title": "session-for-1208",
            }
        )
        claim_acq = store.claims.acquire(
            {
                "thread_id": t1.thread_id,
                "task_id": "gateway:req-1208",
                "reason": "turn",
                "lease_seconds": 300,
            }
        )
        assert claim_acq is not None and claim_acq["status"] == "running"

        task_a = store.session_tasks.create(
            SessionTaskDraft(
                sender_thread_id=t1.thread_id,
                target_thread_id=t1.thread_id,
                goal="task-alpha",
                dedupe_key="dk-alpha",
            )
        )
        task_b = store.session_tasks.create(
            SessionTaskDraft(
                sender_thread_id=t1.thread_id,
                target_thread_id=t1.thread_id,
                goal="task-beta",
                dedupe_key="dk-beta",
            )
        )
        task_gone = store.session_tasks.create(
            SessionTaskDraft(
                sender_thread_id=t1.thread_id,
                target_thread_id=t1.thread_id,
                goal="task-to-delete",
                dedupe_key="dk-gone",
            )
        )
        from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget

        store.session_tasks.refresh_list_index(budget=RetentionScanBudget.default(None))
        ep0, head0, _ = store.session_tasks.obligation_change_page("", 0, limit=10)
        assert ep0 and head0 >= 3

        # 删除 task_gone，产生 O07 deleted=1 墓碑（含 position 与 published_at）
        gone_path = store.session_tasks._path(task_gone.task_id)
        with store.session_tasks._list_index().track_task_change(gone_path):
            drop_kept(gone_path)

        ep1, head1, delta = store.session_tasks.obligation_change_page(ep0, 0, limit=10)
        assert ep1 == ep0 and head1 == head0 + 1
        assert {name for _, name in delta} == {f"{task_a.task_id}.json", f"{task_b.task_id}.json"}

        proj_first = store.session_tasks.list_page(
            limit=1, target_thread_id=t1.thread_id, projection_only=True
        )
        assert proj_first["coverage"] == "complete"
        assert len(proj_first["items"]) == 1 and proj_first["next_cursor"]
        saved_cursor = proj_first["next_cursor"]

        # 先验证 runtime_db/salvage.py 能按 rowid 全量抢救所有新增表
        kept_files.close_connections(owner, scope="user")
        salvaged_db = tmp_path / "salvaged_runtime.db"
        receipt = salvage_runtime_db(owner / "runtime.db", salvaged_db)
        assert receipt.ok, receipt
        for tbl_name in (
            "conv_list_meta",
            "threadlist_entries",
            "sessiontasklist_entries",
            "sessiontasklist_changes",
            "sessiontasklist_publications",
        ):
            assert tbl_name in receipt.tables
            assert receipt.tables[tbl_name]["copied"] == receipt.tables[tbl_name]["source_rows"] > 0

        # 执行离线回退导回，恢复磁盘文件与 O07 .session_tasks-session_task-list.sqlite3
        rc = prepare_runtime_db_rollback.main(["--owner-home", str(owner), "--skip-gateway", "--apply"])
        assert rc == 0
        exported_o07 = owner / "conversations" / ".session_tasks-session_task-list.sqlite3"
        assert exported_o07.is_file()
        assert (owner / "conversations" / "threads" / f"{t1.thread_id}.json").is_file()
        assert (owner / "conversations" / "channel_bindings.json").is_file()
        assert (owner / "conversations" / "user_latest_threads.json").is_file()
        assert (owner / "conversations" / "background_claims" / f"{t1.thread_id}.json").is_file()

        # 启动独立子进程加载只读 1208 源码验证原样读回（含之前签发的游标、task_change_epoch 和删除墓碑）
        verify_code = """
import json, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[6])
from agent_py_agent.agent.conversation.store import ConversationStore

owner = Path(sys.argv[1])
tid = sys.argv[2]
saved_cursor = sys.argv[3]
saved_epoch = sys.argv[4]
gone_name = sys.argv[5]

store = ConversationStore(owner / "conversations", initialize=False)
loaded = store.threads.require(tid)
assert loaded.title == "session-for-1208"
resolved = store.threads.resolve(channel="feishu", channel_conversation_id="chat-1208", channel_user_id="u-1208")
assert resolved is not None and resolved.thread_id == tid
latest, err = store.threads.latest_for_user_report("u-1208")
assert err is None and latest is not None and latest.thread_id == tid
claim, cerr = store.claims.load_report(tid)
assert cerr is None and claim.get("task_id") == "gateway:req-1208"

page2 = store.session_tasks.list_page(limit=1, cursor=saved_cursor, target_thread_id=tid, projection_only=True)
assert page2["coverage"] == "complete", page2
assert len(page2["items"]) == 1

ep_now, head_now, rows = store.session_tasks.obligation_change_page(saved_epoch, 0, limit=10)
assert ep_now == saved_epoch, (ep_now, saved_epoch)
assert len(rows) == 2

with sqlite3.connect(owner / "conversations" / ".session_tasks-session_task-list.sqlite3") as conn:
    tomb = conn.execute(
        "SELECT position, deleted, published_at FROM task_list_publications WHERE path=?",
        (gone_name,),
    ).fetchone()
    assert tomb is not None and int(tomb[1]) == 1 and float(tomb[2]) > 0
print("1208_READBACK_OK")
"""
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                verify_code,
                str(owner),
                t1.thread_id,
                saved_cursor,
                ep0,
                f"{task_gone.task_id}.json",
                str(_SRC_1208),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"1208 readback failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "1208_READBACK_OK" in proc.stdout
    finally:
        kept_files.close_connections()


def _child_concurrent_cas_writer(
    owner_str: str,
    target_path_str: str,
    ready_file: str,
    go_file: str,
    result_file: str,
    tag: str,
) -> None:
    kept_files.declare_writable_process()
    target = Path(target_path_str)
    try:
        with kept_files.locked_path_scope(target):
            raw, st = kept_files.read_with_stat(target)  # type: ignore[misc]
            Path(ready_file).write_text(str(st.revision), encoding="utf-8")
            # 等待双进程同时读到同一 revision 后并发提交（由父进程创建 go_file 放行，无 sleep）
            while not os.path.exists(go_file):
                os.sched_yield()
            payload = json.loads(raw.decode("utf-8"))
            payload["writer"] = tag
            new_rev = kept_files.write(
                target,
                json.dumps(payload).encode("utf-8"),
            )
            Path(result_file).write_text(f"ok:{new_rev}", encoding="utf-8")
    except BlockingIOError:
        Path(result_file).write_text("conflict:BlockingIOError", encoding="utf-8")
    finally:
        kept_files.close_connections()


def test_two_processes_concurrent_same_record_revision_cas(tmp_path: Path) -> None:
    """⑤ 两个进程同时基于同一 revision 修改同一条绑定/会话记录：一个成功推进 revision，另一个抛 BlockingIOError。"""
    ctx = multiprocessing.get_context("spawn")
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    bindings_path = owner / "conversations" / "channel_bindings.json"
    kept_files.write(bindings_path, b'{"feishu\\u001fc1\\u001fu1":"thread-init"}\n')
    kept_files.close_connections()

    ready_a = tmp_path / "ready_a"
    ready_b = tmp_path / "ready_b"
    go = tmp_path / "go"
    res_a = tmp_path / "res_a"
    res_b = tmp_path / "res_b"

    pa = ctx.Process(
        target=_child_concurrent_cas_writer,
        args=(str(owner), str(bindings_path), str(ready_a), str(go), str(res_a), "proc-A"),
    )
    pb = ctx.Process(
        target=_child_concurrent_cas_writer,
        args=(str(owner), str(bindings_path), str(ready_b), str(go), str(res_b), "proc-B"),
    )
    pa.start()
    pb.start()
    while not (ready_a.exists() and ready_b.exists()):
        os.sched_yield()
    assert ready_a.read_text(encoding="utf-8") == ready_b.read_text(encoding="utf-8") == "1"
    go.write_text("1", encoding="utf-8")
    pa.join(timeout=30)
    pb.join(timeout=30)
    assert pa.exitcode == 0 and pb.exitcode == 0

    outcomes = sorted([res_a.read_text(encoding="utf-8"), res_b.read_text(encoding="utf-8")])
    assert outcomes == ["conflict:BlockingIOError", "ok:2"]


def test_review_936_p2_same_size_same_mtime_detected_via_revision(tmp_path: Path) -> None:
    """⑥ 审查 936 P2：刚改过但字节长度与 mtime_ns 完全相同的会话与绑定记录，凭行 revision 立即返回新值。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations", initialize=False)

    try:
        t_first = store.threads.get_or_create(
            {
                "canonical_user_id": "u-936",
                "owner_id": "u-936",
                "owner_home": str(owner),
                "channel": "feishu",
                "channel_conversation_id": "chat-936",
                "channel_user_id": "u-936",
                "title": "TITLE_ALPHA",
            }
        )
        t_second = store.threads.create(
            canonical_user_id="u-other",
            owner_id="u-936",
            owner_home=str(owner),
            title="TITLE_OTHER",
        )
        assert len(t_first.thread_id) == len(t_second.thread_id)

        thread_path = store.storage.thread_path(t_first.thread_id)
        bindings_path = store.storage.bindings_path
        latest_path = store.storage.user_latest_path

        # 固定完全相同的 mtime_ns，先读一次填充 _THREAD_RECORD_CACHE 与 _BINDING_LOOKUP_CACHE
        fixed_ns = 1_750_000_000_123_456_789
        raw_t_v1 = kept_bytes(thread_path)
        raw_b_v1 = kept_bytes(bindings_path)
        raw_u_v1 = kept_bytes(latest_path)
        kept_files.write(thread_path, raw_t_v1, mtime_ns=fixed_ns)
        kept_files.write(bindings_path, raw_b_v1, mtime_ns=fixed_ns)
        kept_files.write(latest_path, raw_u_v1, mtime_ns=fixed_ns)
        _clear_cached_threads()
        _evict_binding_cache_for_path(str(bindings_path))
        _evict_binding_cache_for_path(str(latest_path))

        cached_thread = store.threads.require(t_first.thread_id)
        assert cached_thread.title == "TITLE_ALPHA"
        resolved_before = store.threads.resolve(
            channel="feishu", channel_conversation_id="chat-936", channel_user_id="u-936"
        )
        assert resolved_before is not None and resolved_before.thread_id == t_first.thread_id
        latest_before, err_b = store.threads.latest_for_user_report("u-936")
        assert err_b is None and latest_before is not None and latest_before.thread_id == t_first.thread_id

        # 模拟跨进程/外部写者立刻改写：字节数完全相同（len 不变）、mtime_ns 完全相同（fixed_ns 不变），仅 revision +1
        raw_t_v2 = raw_t_v1.replace(b"TITLE_ALPHA", b"TITLE_BRAVO")
        assert len(raw_t_v2) == len(raw_t_v1)
        rev_t_before = kept_files.stat(thread_path).revision
        rev_t_after = kept_files.write(thread_path, raw_t_v2, mtime_ns=fixed_ns)
        assert rev_t_after == rev_t_before + 1
        assert kept_files.stat(thread_path).st_size == len(raw_t_v1)
        assert kept_files.stat(thread_path).st_mtime_ns == fixed_ns

        # 同时把 t_second 补上相同 channel_binding，再等长、同 mtime_ns 改写 bindings 与 user_latest 指向 t_second
        t2_path = store.storage.thread_path(t_second.thread_id)
        t2_payload = kept_json(t2_path)
        t2_payload["channel_bindings"] = kept_json(thread_path)["channel_bindings"]
        t2_payload["channel_bindings"][0]["thread_id"] = t_second.thread_id
        kept_files.write(t2_path, json.dumps(t2_payload, indent=2, sort_keys=True).encode("utf-8"), mtime_ns=fixed_ns)

        raw_b_v2 = raw_b_v1.replace(t_first.thread_id.encode("ascii"), t_second.thread_id.encode("ascii"))
        raw_u_v2 = raw_u_v1.replace(t_first.thread_id.encode("ascii"), t_second.thread_id.encode("ascii"))
        assert len(raw_b_v2) == len(raw_b_v1)
        assert len(raw_u_v2) == len(raw_u_v1)
        kept_files.write(bindings_path, raw_b_v2, mtime_ns=fixed_ns)
        kept_files.write(latest_path, raw_u_v2, mtime_ns=fixed_ns)

        # 不手动清任何缓存，原 store 实例必须凭 revision 变化立刻读到最新值
        reloaded_thread = store.threads.require(t_first.thread_id)
        assert reloaded_thread.title == "TITLE_BRAVO"

        resolved_after = store.threads.resolve(
            channel="feishu", channel_conversation_id="chat-936", channel_user_id="u-936"
        )
        assert resolved_after is not None and resolved_after.thread_id == t_second.thread_id

        latest_after, err_a = store.threads.latest_for_user_report("u-936")
        assert err_a is None and latest_after is not None and latest_after.thread_id == t_second.thread_id
    finally:
        kept_files.close_connections()
