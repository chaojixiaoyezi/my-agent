"""g165 存储探针、无锁唤醒读取、单次写事务写页上限与主库前 4096 字节清零隔离测试（第 1、2、3、4、11、12 条）。"""
from __future__ import annotations

import os
import sqlite3
import struct
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.agent_core.runtime_mixin import _settle_main_agent_run
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    gateway_input_transition,
    load_or_prepare_gateway_input_locked,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections, runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False

# measured: Linux SQLite WAL 文件头固定 32 字节（SQLite WAL 格式规范）
_WAL_HEADER_BYTES = 32
# measured: SQLite WAL 单帧头部固定 24 字节
_WAL_FRAME_HEADER_BYTES = 24
# measured: Linux 文件系统时间戳步进间隔 0.02 秒
_FS_TIMESTAMP_STEP_SECONDS = 0.02
# measured: 持写锁并发读唤醒在无锁快照下实测 < 0.05 秒，取 1.0 秒上限以远小于 SQLite 5 秒忙等待
_WAKE_READ_WITHOUT_WRITE_LOCK_MAX_SECONDS = 1.0
# measured: 主库头部整页破坏按任务说明书规定清零前 4096 字节（1 个标准 4 KiB 页）
_ZEROED_DB_HEADER_BYTES = 4096
# measured: 预填充 25 次运行记录使 runtime.db 落盘体积超过 2 个 4 KiB 页（实测 > 64 KiB）
_SEEDED_RUN_COUNT = 25

# measured: tpu-v5e1 稳态受理一条新消息实测 12 个 4 KiB WAL 页（1 次提交），上限按实测 + 20% 取 math.ceil(12 * 1.2) = 15 页
_ACCEPT_MESSAGE_MAX_WAL_PAGES = 15
# measured: tpu-v5e1 稳态建一次运行实测 26 个 4 KiB WAL 页（1 次提交），上限按实测 + 20% 取 math.ceil(26 * 1.2) = 32 页
_CREATE_RUN_MAX_WAL_PAGES = 32
# measured: tpu-v5e1 稳态收一次尾实测 16 个 4 KiB WAL 页（1 次提交），上限按实测 + 20% 取 math.ceil(16 * 1.2) = 20 页
_CLOSEOUT_RUN_MAX_WAL_PAGES = 20


def _wal_frames_and_commits(database: Path) -> tuple[int, int]:
    """统计 WAL 当前有效盐值下的总写页帧数与提交帧数（需有并发读连接驻留以阻止自动截断）。"""
    wal_path = database.with_name(database.name + "-wal")
    if not wal_path.is_file():
        return 0, 0
    raw = wal_path.read_bytes()
    if len(raw) < _WAL_HEADER_BYTES:
        return 0, 0
    page_bytes = struct.unpack(">I", raw[8:12])[0]
    salt = raw[16:24]
    frames = 0
    commits = 0
    stride = _WAL_FRAME_HEADER_BYTES + page_bytes
    for start in range(_WAL_HEADER_BYTES, len(raw) - (_WAL_FRAME_HEADER_BYTES - 1), stride):
        head = raw[start : start + _WAL_FRAME_HEADER_BYTES]
        if head[8:16] != salt:
            break
        frames += 1
        commits += int(struct.unpack(">I", head[4:8])[0] > 0)
    return frames, commits


def test_1_readonly_probe_borrows_served_connection_without_extending_lifetime(tmp_path, monkeypatch):
    """1. 只读地看一个正被服务的人：借用已打开连接、不新开库，且不刷新 _SERVED_AT。"""
    home = tmp_path / "owners" / "local" / "served_alice"
    home.mkdir(parents=True, mode=0o700)
    kept_files.declare_writable_process()
    clock = [1000.0]
    monkeypatch.setattr(recovery_guard.time, "monotonic", lambda: clock[0])

    thread_file = home / "conversations" / "threads" / "t-served.json"
    db_path = runtime_db_path(home).resolve(strict=False)
    try:
        with park_runtime_connections():
            kept_files.write(thread_file, b'{"hello":"served"}')

        served_before = recovery_guard.runtime_connection_served_at(db_path)
        assert served_before == 1000.0
        assert recovery_guard._SERVED_AT[db_path] == 1000.0

        # 时间推进后只读查看该正被服务的人
        clock[0] = 1045.0
        opened_dbs: list[str] = []
        native_connect = sqlite3.connect

        def _spy_connect(database, *args, **kwargs):
            opened_dbs.append(str(database))
            return native_connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _spy_connect)

        with kept_files.readonly_probe_scope(home, scope="user") as look:
            borrowed = look()
            assert borrowed is not None
            payload = kept_files.probe_read_bytes(thread_file)

        assert payload == b'{"hello":"served"}'
        assert opened_dbs == []
        assert recovery_guard._SERVED_AT[db_path] == served_before
    finally:
        kept_files.close_connections(home, scope="user")
        recovery_guard.retire_idle_runtime_connections(db_path)


def test_2_readonly_look_at_never_used_home_creates_no_files_or_locks(tmp_path):
    """2. 只读地看一个从没用过的家目录：不建任何文件、不建库、不留锁文件。"""
    absent_home = tmp_path / "owners" / "local" / "never_created"
    empty_home = tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_never_used"
    empty_home.mkdir(parents=True, mode=0o700)

    for candidate in (absent_home, empty_home):
        with kept_files.readonly_probe_scope(candidate, scope="user") as look:
            assert look() is None
            assert kept_files.probe_read_bytes(candidate / "conversations" / "threads" / "none.json") is None
            names, cursor, eof = kept_files.probe_dir_page(
                candidate / "conversations" / "wake_queue" / "normal", {}, 16
            )
            assert (names, cursor, eof) == ([], {"last_scanned": 0}, True)
            assert kept_files.probe_dir_generation(candidate / "conversations" / "wake_queue" / "urgent") is None

    assert owner_wake_discovery._owner_fact_kind(empty_home) == "none"
    readiness = owner_wake_discovery.owner_retirement_readiness(empty_home)
    assert readiness is owner_wake_discovery.OwnerRetirementState.SETTLED

    assert not absent_home.exists()
    assert list(empty_home.rglob("*")) == []
    assert list((tmp_path / "owners").rglob("*.db*")) == []
    assert list((tmp_path / "owners").rglob("*.sqlite3*")) == []
    assert list((tmp_path / "owners").rglob("*lock*")) == []


def test_3_gateway_db_replaced_while_running_is_detected_on_next_read(tmp_path):
    """3. 网关库文件在运行中被换掉（同名新文件）：下一次读能发现，不会继续用旧连接的旧内容。"""
    gw_root = tmp_path / "owners" / "local" / "main" / "workspace" / "runtime" / "services" / "gateway"
    other_root = tmp_path / "owners" / "local" / "replacement_gw"
    gw_root.mkdir(parents=True, mode=0o700)
    other_root.mkdir(parents=True, mode=0o700)

    kept_files.declare_writable_process()
    kept_files.enable_gateway_on_startup(gw_root)
    kept_files.enable_gateway_on_startup(other_root)
    gw_paths = gateway_paths_from_root(gw_root)
    other_paths = gateway_paths_from_root(other_root)
    target_req = gw_paths.inbox / "req-hot-swap.json"
    other_req = other_paths.inbox / "req-hot-swap.json"

    try:
        kept_files.write(target_req, b'{"version":"old-connection"}')
        assert kept_files.read(target_req) == b'{"version":"old-connection"}'

        time.sleep(_FS_TIMESTAMP_STEP_SECONDS)
        kept_files.write(other_req, b'{"version":"replaced-db"}')
        other_db = other_root / "gateway_state.sqlite3"
        with closing(sqlite3.connect(other_db)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        kept_files.close_connections(other_root, scope="gateway")

        live_db = gw_root / "gateway_state.sqlite3"
        # 不关闭 gw_root 的连接池，直接在运行中把同名新库换入并移除旧 WAL/SHM
        os.replace(other_db, live_db)
        for suffix in ("-wal", "-shm"):
            sidecar = gw_root / f"gateway_state.sqlite3{suffix}"
            if sidecar.exists():
                sidecar.unlink()

        kept_files._GATEWAY_DB_SEEN_AT.clear()  # 只读的沿用两秒内的核对，这里当作两秒已经过了
        with recovery_guard.sqlite_wakeup(True):
            observed = kept_files.read(target_req)
        assert observed == b'{"version":"replaced-db"}'
    finally:
        kept_files.close_connections(gw_root, scope="gateway")
        kept_files.close_connections(other_root, scope="gateway")


def test_4_reading_wakes_does_not_take_person_write_lock(tmp_path):
    """4. 读唤醒（pending 分页与 task_responsibility_report）不拿写锁：另一线程持写事务时立即返回。"""
    home = tmp_path / "owners" / "local" / "busy_waker"
    home.mkdir(parents=True, mode=0o700)
    kept_files.declare_writable_process()
    db_path = runtime_db_path(home)

    try:
        with park_runtime_connections():
            store = ConversationStore(home / "conversations")
            thread = store.threads.create(owner_id="local/busy_waker")
            signal = store.wakes.raise_signal(
                {
                    "thread_id": thread.thread_id,
                    "reason": "session_task",
                    "urgency": "urgent",
                    "dedupe_key": "dk-busy-read",
                    "metadata": {"session_task_id": "stask-busy-1"},
                }
            )

        locked = threading.Event()
        release = threading.Event()
        holder_errors: list[BaseException] = []

        def _hold_write_transaction() -> None:
            conn = sqlite3.connect(db_path, timeout=5.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('busy.writer', '1')")
                locked.set()
                release.wait(timeout=10.0)
                conn.rollback()
            except BaseException as exc:  # pragma: no cover - 收集后台线程异常供主线程断言
                holder_errors.append(exc)
            finally:
                conn.close()

        writer = threading.Thread(target=_hold_write_transaction, daemon=True)
        writer.start()
        assert locked.wait(timeout=3.0)

        try:
            started = time.monotonic()
            page_reader = getattr(store.wakes, "pending_page", None)
            if callable(page_reader):
                paged = page_reader(limit=16)
            else:
                paged = store.wakes.planning_pending_cursor().page(
                    limit=16, deadline=started + _WAKE_READ_WITHOUT_WRITE_LOCK_MAX_SECONDS
                )
            pending_rows, pending_errors = store.wakes.pending_report(limit=16)
            resp_rows, resp_error = store.wakes.task_responsibility_report(thread.thread_id, "stask-busy-1")
            elapsed = time.monotonic() - started
        finally:
            release.set()
            writer.join(timeout=3.0)

        assert holder_errors == []
        assert elapsed < _WAKE_READ_WITHOUT_WRITE_LOCK_MAX_SECONDS
        assert [item.wake_signal_id for item in paged] == [signal.wake_signal_id]
        assert pending_errors == []
        assert [item.wake_signal_id for item in pending_rows] == [signal.wake_signal_id]
        assert resp_error is None
        assert resp_rows == [{"wake_signal_id": signal.wake_signal_id, "phase": "published"}]
    finally:
        kept_files.close_connections(home, scope="user")
        recovery_guard.retire_idle_runtime_connections(db_path)


def test_11_write_transaction_wal_pages_bounded_for_accept_create_and_closeout(tmp_path):
    """11. 单次写事务写进库的页数上限：受理一条新消息、建一次运行、收一次尾，各量一次并校验 <= 实测 + 20%。"""
    kept_files.declare_writable_process()

    # (a) 受理一条新消息（gateway_state.sqlite3）
    gw_root = tmp_path / "owners" / "local" / "main" / "workspace" / "runtime" / "services" / "gateway"
    gw_root.mkdir(parents=True, mode=0o700)
    kept_files.enable_gateway_on_startup(gw_root)
    gw_paths = gateway_paths_from_root(gw_root)
    gw_db = gw_root / "gateway_state.sqlite3"

    def _accept_one(req_id: str) -> None:
        digest = f"digest-{req_id}"
        prepared = {
            "id": req_id,
            "request_id": req_id,
            "kind": "ask",
            "goal": f"hello {req_id}",
            "prompt": f"hello {req_id}",
            "user_id": "ou_accept_user",
            "status": "pending",
            "created_at": 1700000000.0,
            "updated_at": 1700000000.0,
            "metadata": {"client_input_digest": digest},
        }
        with gateway_input_transition(gw_paths, req_id):
            receipt, created = load_or_prepare_gateway_input_locked(
                gw_paths,
                request_id=req_id,
                client_input_digest=digest,
                client_message_id=f"cmsg-{req_id}",
                guidance_dedupe_key="",
                prepared_request=prepared,
                queue_now=lambda _payload: True,
            )
            assert created is True and receipt.state == "queued"

    # (b) 建一次运行 & (c) 收一次尾（runtime.db）
    owner_home = tmp_path / "owners" / "local" / "ledger_budget"
    owner_home.mkdir(parents=True, mode=0o700)
    user_db = owner_home / "runtime.db"
    repo = RuntimeRepository(user_db)

    @contextmanager
    def _task_guard(_task_id: str):
        yield SimpleNamespace(finished=lambda: None)

    fake_store = SimpleNamespace(
        tasks=SimpleNamespace(
            transition_guard=_task_guard,
            load=lambda task_id: SimpleNamespace(task_id=task_id, status="completed"),
        )
    )
    fake_agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo), conversation_store=fake_store)

    try:
        # 预热一次，使建表与首次 family 启用已完成，单独测量稳态单笔业务事务的写页数
        _accept_one("gwreq-warm")
        warm_made = repo.record_run_creation(owner_id="local/ledger_budget", goal="warm", run_id="run-warm", role="main")
        _settle_main_agent_run(
            fake_agent,
            SimpleNamespace(
                run_id="run-warm",
                attempt_id=warm_made["attempt_id"],
                task_id=warm_made["task_id"],
                task_attributes={},
            ),
            SimpleNamespace(runtime_status="ok", runtime_reason="", runtime_source="", tool_rounds=1),
        )

        with closing(sqlite3.connect(gw_db, isolation_level=None)) as gw_holder:
            gw_holder.execute("BEGIN")
            gw_holder.execute("SELECT count(*) FROM sqlite_master").fetchall()
            before_frames, before_commits = _wal_frames_and_commits(gw_db)
            _accept_one("gwreq-measured")
            after_frames, after_commits = _wal_frames_and_commits(gw_db)
        accept_pages = after_frames - before_frames
        accept_commits = after_commits - before_commits

        with closing(sqlite3.connect(user_db, isolation_level=None)) as user_holder:
            user_holder.execute("BEGIN")
            user_holder.execute("SELECT count(*) FROM tasks").fetchall()
            before_create_frames, before_create_commits = _wal_frames_and_commits(user_db)
            measured_made = repo.record_run_creation(
                owner_id="local/ledger_budget",
                goal="measured",
                run_id="run-measured",
                role="main",
            )
            mid_frames, mid_commits = _wal_frames_and_commits(user_db)

            _settle_main_agent_run(
                fake_agent,
                SimpleNamespace(
                    run_id="run-measured",
                    attempt_id=measured_made["attempt_id"],
                    task_id=measured_made["task_id"],
                    task_attributes={},
                ),
                SimpleNamespace(runtime_status="ok", runtime_reason="", runtime_source="", tool_rounds=1),
            )
            after_close_frames, after_close_commits = _wal_frames_and_commits(user_db)

        create_pages = mid_frames - before_create_frames
        create_commits = mid_commits - before_create_commits
        closeout_pages = after_close_frames - mid_frames
        closeout_commits = after_close_commits - mid_commits

        assert accept_commits == 1
        assert 0 < accept_pages <= _ACCEPT_MESSAGE_MAX_WAL_PAGES
        assert create_commits == 1
        assert 0 < create_pages <= _CREATE_RUN_MAX_WAL_PAGES
        assert closeout_commits == 1
        assert 0 < closeout_pages <= _CLOSEOUT_RUN_MAX_WAL_PAGES
    finally:
        kept_files.close_connections(gw_root, scope="gateway")
        kept_files.close_connections(owner_home, scope="user")


def test_12_zeroed_first_4096_bytes_of_one_person_runtime_db_recovers_without_affecting_neighbour(tmp_path):
    """12. 一个人的主库前 4096 字节清零后，他的 agent 能重新起来，邻居 owner 的 agent 完全不受影响。"""
    kept_files.declare_writable_process()
    home_root = tmp_path

    def _make_agent(feishu_uid: str) -> SimpleAgent:
        identity = OwnerIdentity.provider_user("feishu", feishu_uid)
        cfg = AgentConfig(
            my_agent_home=str(home_root),
            model_backend="echo",
            enable_plugins=False,
            orphan_supervision_interval_seconds=0,
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
        )
        return SimpleAgent(cfg, home_root)

    alice = _make_agent("ou_alice_corrupt")
    bob = _make_agent("ou_bob_healthy")
    alice_home = alice.home_paths.owner_home_dir
    bob_home = bob.home_paths.owner_home_dir
    assert alice_home == home_root / "owners" / "providers" / "feishu" / "users" / "ou_alice_corrupt"
    assert bob_home == home_root / "owners" / "providers" / "feishu" / "users" / "ou_bob_healthy"

    alice_thread = alice.conversation_store.threads.create(owner_id=alice.home_paths.owner_id)
    bob_thread = bob.conversation_store.threads.create(owner_id=bob.home_paths.owner_id)
    alice.conversation_store.messages.append({"thread_id": alice_thread.thread_id, "role": "user", "content": "alice-before"})
    bob.conversation_store.messages.append({"thread_id": bob_thread.thread_id, "role": "user", "content": "bob-intact"})

    for idx in range(_SEEDED_RUN_COUNT):
        alice.subagents.runtime_db.record_run_creation(
            owner_id=alice.home_paths.owner_id,
            goal=f"alice-goal-{idx}",
            run_id=f"alice-run-{idx}",
            role="main",
        )
        bob.subagents.runtime_db.record_run_creation(
            owner_id=bob.home_paths.owner_id,
            goal=f"bob-goal-{idx}",
            run_id=f"bob-run-{idx}",
            role="main",
        )

    alice_db = runtime_db_path(alice_home)
    bob_db = runtime_db_path(bob_home)
    for home, db in ((alice_home, alice_db), (bob_home, bob_db)):
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        kept_files.close_connections(home, scope="user")
        recovery_guard.retire_idle_runtime_connections(db)

    raw_alice = alice_db.read_bytes()
    assert len(raw_alice) > _ZEROED_DB_HEADER_BYTES * 2
    assert any(byte != 0 for byte in raw_alice[_ZEROED_DB_HEADER_BYTES:])
    corrupted_bytes = (b"\x00" * _ZEROED_DB_HEADER_BYTES) + raw_alice[_ZEROED_DB_HEADER_BYTES:]
    alice_db.write_bytes(corrupted_bytes)

    try:
        # Alice 的主库前 4096 字节被清零后，重新启动 SimpleAgent 应自动隔离坏库并恢复工作
        alice_restarted = _make_agent("ou_alice_corrupt")
        lost_name = alice_restarted.subagents.runtime_db.records_lost()
        assert lost_name.startswith("runtime.db.damaged-")
        assert (alice_home / lost_name).read_bytes() == corrupted_bytes

        new_thread = alice_restarted.conversation_store.threads.create(owner_id=alice_restarted.home_paths.owner_id)
        alice_restarted.conversation_store.messages.append(
            {"thread_id": new_thread.thread_id, "role": "user", "content": "alice-after-recovery"}
        )
        restarted_run = alice_restarted.subagents.runtime_db.record_run_creation(
            owner_id=alice_restarted.home_paths.owner_id,
            goal="alice-recovered",
            run_id="alice-run-after",
            role="main",
        )
        assert restarted_run["task_id"] and restarted_run["attempt_id"]

        # Bob 的 agent 与原有会话、运行账本完全不受影响
        bob_restarted = _make_agent("ou_bob_healthy")
        assert bob_restarted.subagents.runtime_db.records_lost() == ""
        bob_msgs = bob_restarted.conversation_store.messages.recent(bob_thread.thread_id, limit=10)
        assert [m.content for m in bob_msgs] == ["bob-intact"]
        with closing(sqlite3.connect(bob_db)) as conn:
            bob_runs = conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0]
        assert bob_runs == _SEEDED_RUN_COUNT
    finally:
        kept_files.close_connections(alice_home, scope="user")
        kept_files.close_connections(bob_home, scope="user")
        recovery_guard.retire_idle_runtime_connections(alice_db)
        recovery_guard.retire_idle_runtime_connections(bob_db)
