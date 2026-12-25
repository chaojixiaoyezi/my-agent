"""g126 / 922-D: 唤醒信号进 kept_files + 唤醒责任定位（O10）进本人 runtime.db 验收测试。"""
from __future__ import annotations

import builtins
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_wakes import _read_wake_signal_entry
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests._old_release_trees import release_1208

_WAKE_PUB_1208_CORE = '''\
def _create_task_index(connection, coverage: str) -> None:
    connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("CREATE TABLE locators (thread_id TEXT NOT NULL, task_id TEXT NOT NULL, "
        "wake_id TEXT NOT NULL, dedupe_key TEXT NOT NULL, urgency TEXT NOT NULL, receipt_required INTEGER NOT NULL, "
        "PRIMARY KEY(thread_id, task_id, wake_id))")
    connection.executemany("INSERT INTO metadata VALUES (?, ?)", (
        ("schema", "wake-task-locators.v1"), ("coverage", coverage)))
'''

_WAKE_PUB_1208_REPORT = '''\
def task_responsibility_report(storage: ConversationStorage, thread_id: str, task_id: str):
    try:
        with closing(_task_index_connection(storage)) as connection:
            metadata = dict(connection.execute("SELECT key, value FROM metadata"))
            if metadata != {"schema": "wake-task-locators.v1", "coverage": "complete"}:
                raise DataCorruptionError("task wake locator coverage is unknown")
            locators = connection.execute("SELECT wake_id, dedupe_key, urgency, receipt_required FROM locators "
                "WHERE thread_id=? AND task_id=? ORDER BY wake_id", (thread_id, task_id)).fetchall()
        rows = [fact for locator in locators if (fact := _task_locator_fact(storage, thread_id, task_id, locator)) is not None]
        return rows, None
    except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError) as exc:
        return [], runtime_error_report(exc, context="conversation.wake_task_responsibility.read")
'''

_WAKE_PUB_1208_REBUILD = '''\
def _task_projection_sources(storage: ConversationStorage):
    for kind in ("urgent", "normal"):
        for path in (storage.wake_queue_dir / kind).glob("*.json"):
            record = _read_record(path)
            if record is None:
                raise DataCorruptionError("task wake queue record missing during rebuild")
            signal = _signal(record)
            if path.stem != signal.wake_signal_id:
                raise DataCorruptionError("task wake filename identity conflicts")
            if signal.status == "pending" and session_task_identity(signal) is not None:
                yield signal, bool(signal.dedupe_key and storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key).is_file())
    for path in storage.wake_dedupe_dir.glob("*.json"):
        record = _read_record(path)
        if record is None:
            raise DataCorruptionError("task wake receipt missing during rebuild")
        if record.get("schema_version") == _LEGACY_SCHEMA:
            signal = _read_existing_identity(storage, str(record.get("wake_signal_id") or ""))
            if signal is None or (signal.thread_id, signal.dedupe_key) != (record.get("thread_id"), record.get("dedupe_key")):
                raise DataCorruptionError("legacy task publication has no canonical signal")
        else:
            _, frozen = _frozen_pair(record, record.get("thread_id"), record.get("dedupe_key"))
            if session_task_identity(frozen) is None:
                continue
            signal = _installed_signal(storage, frozen)
            if signal is None:
                if record["phase"] != "prepared":
                    raise DataCorruptionError("published task wake is missing during rebuild")
                signal = frozen
        if signal.status == "pending" and session_task_identity(signal) is not None:
            yield signal, True


def _rebuild_task_index_locked(storage: ConversationStorage) -> None:
    import tempfile

    from ..io.sqlite_pool import open_budgeted_sqlite

    descriptor, name = tempfile.mkstemp(prefix=".task-responsibility-", suffix=".sqlite3", dir=storage.wake_queue_dir)
    os.close(descriptor)
    temporary = Path(name)
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=5.0)) as connection, connection:
            _create_task_index(connection, "unknown")
        with closing(open_budgeted_sqlite(temporary, timeout=5.0)) as connection, connection:
            for signal, receipt_required in _task_projection_sources(storage):
                connection.execute("INSERT OR REPLACE INTO locators VALUES (?, ?, ?, ?, ?, ?)",
                    (*session_task_identity(signal), signal.wake_signal_id, signal.dedupe_key, signal.urgency, int(receipt_required)))
            connection.execute("UPDATE metadata SET value='complete' WHERE key='coverage'")
    finally:
        os.replace(temporary, storage.wake_task_index_path)
        if os.name == "posix":
            descriptor = os.open(storage.wake_queue_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
'''


def _load_1208_wake_reader() -> ModuleType:
    # 每次都和 1208 原样源码逐字核对
    host_file = release_1208() / "agent_py_agent/agent/conversation/store_wake_publication.py"
    host_src = host_file.read_text(encoding="utf-8")
    assert _WAKE_PUB_1208_CORE in host_src
    assert _WAKE_PUB_1208_REPORT in host_src
    header = """
from __future__ import annotations
import json, os, sqlite3
from contextlib import closing
from pathlib import Path
from ..common.opaque_id import validate_opaque_id
from ..io.sqlite_pool import open_budgeted_sqlite
from ..runtime_errors import DataCorruptionError, runtime_error_report
from .models import WakeSignal
from .store_layout import ConversationStorage
from .store_wake_publication import (
    _frozen_pair,
    _installed_signal,
    _read_existing_identity,
    _read_record,
    _signal,
    _task_locator_fact,
    publication_receipt,
    session_task_identity,
)
_LEGACY_SCHEMA = "wake_dedupe.v1"

def _task_index_connection(storage: ConversationStorage, *, writable: bool = False, blocking: bool = True):
    mode = "rw" if writable else "ro"
    return open_budgeted_sqlite(
        storage.wake_task_index_path,
        storage.wake_task_index_path.resolve().as_uri() + "?mode=" + mode,
        uri=True,
        timeout=5.0 if blocking else 0,
    )
"""
    source = chr(10).join((header, _WAKE_PUB_1208_CORE, _WAKE_PUB_1208_REPORT, _WAKE_PUB_1208_REBUILD))
    mod = ModuleType("agent_py_agent.agent.conversation._wake_pub_1208")
    mod.__package__ = "agent_py_agent.agent.conversation"
    exec(compile(source, "1208:store_wake_publication.py", "exec"), vars(mod))
    return mod


@pytest.fixture(
    params=[
        "owners/local/main",
        "owners/providers/feishu/users/ou_fc126_wake",
    ],
    ids=["tui", "feishu"],
)
def owner_root(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    root = tmp_path / "home" / Path(request.param)
    root.mkdir(parents=True, exist_ok=True)
    yield root
    kept_files.close_connections(root, scope="user")


def _open_conv_store(conv_root: Path, thread_ids: tuple[str, ...] = ("t-main",)) -> ConversationStore:
    store = ConversationStore(conv_root)
    for tid in thread_ids:
        store.threads.write(ConversationThread(thread_id=tid, canonical_user_id="u1"))
    return store


def test_zero_new_files_locks_and_no_locator_sqlite_across_roots(owner_root: Path):
    owner_conv = owner_root / "conversations"
    ws1_conv = owner_root / "workspace" / "runtime" / "workspaces" / "ws-alpha" / "conversations"
    ws2_conv = owner_root / "workspace" / "runtime" / "workspaces" / "ws-beta" / "conversations"

    s_owner = _open_conv_store(owner_conv, ("t-1",))
    s_ws1 = _open_conv_store(ws1_conv, ("t-1",))
    s_ws2 = _open_conv_store(ws2_conv, ("t-1",))

    # 分别在户级与两个工作区会话库发同 thread_id / task_id 唤醒，验证根键隔离不串
    w_owner = s_owner.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "urgent",
        "root_task_id": "rt-owner",
        "metadata": {"session_task_id": "st-shared"},
        "dedupe_key": "dk-1",
        "now": 100.0,
    })
    w_ws1 = s_ws1.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "normal",
        "root_task_id": "rt-ws1",
        "metadata": {"session_task_id": "st-shared"},
        "now": 101.0,
    })
    obs, w_ws2 = s_ws2.wakes.append_observation(
        {
            "thread_id": "t-1",
            "event_type": "subagent_finished",
            "summary": "done",
            "requires_main_agent": True,
            "now": 102.0,
        },
        {
            "thread_id": "t-1",
            "reason": "session_task",
            "urgency": "urgent",
            "root_task_id": "rt-ws2",
            "metadata": {"session_task_id": "st-shared"},
            "dedupe_key": "dk-obs",
            "now": 102.1,
        },
    )
    assert obs.wake_signal_id == w_ws2.wake_signal_id

    for store, expected_wake, expected_rt in (
        (s_owner, w_owner, "rt-owner"),
        (s_ws1, w_ws1, "rt-ws1"),
        (s_ws2, w_ws2, "rt-ws2"),
    ):
        rows, err = store.wakes.task_responsibility_report("t-1", "st-shared")
        assert err is None
        assert rows == [{"wake_signal_id": expected_wake.wake_signal_id, "phase": "published"}]
        assert publication.root_wake_pending(store.storage, (expected_rt,), "", 16) is True
        assert [x.wake_signal_id for x in store.wakes.pending(thread_id="t-1")] == [expected_wake.wake_signal_id]
        cur = store.wakes.planning_pending_cursor()
        assert [x.wake_signal_id for x in cur.page(limit=16, deadline=time.monotonic() + 5.0)] == [
            expected_wake.wake_signal_id
        ]

    # 消费 ws1 的唤醒不影响 owner 与 ws2
    settled = s_ws1.wakes.mark_handled(w_ws1.wake_signal_id, now=200.0)
    assert settled is not None and settled.status == "handled"
    assert s_ws1.wakes.pending() == []
    assert s_ws1.wakes.task_responsibility_report("t-1", "st-shared") == ([], None)
    assert publication.root_wake_pending(s_ws1.storage, ("rt-ws1",), "", 16) is False
    assert len(s_owner.wakes.task_responsibility_report("t-1", "st-shared")[0]) == 1
    assert len(s_ws2.wakes.task_responsibility_report("t-1", "st-shared")[0]) == 1

    # 磁盘上 0 个 task_responsibility.sqlite3 / .guard、0 个唤醒 JSON、0 个 .lock
    for conv in (owner_conv, ws1_conv, ws2_conv):
        wq = conv / "wake_queue"
        assert not (wq / "task_responsibility.sqlite3").exists()
        assert not (wq / "task_responsibility.guard").exists()
        for sub in ("urgent", "normal", "handled", "dedupe"):
            d = wq / sub
            assert not d.exists() or list(d.iterdir()) == []
        assert list(wq.rglob("*.lock")) == []
        assert list(wq.rglob("*.sqlite3*")) == []


def test_zero_file_calls_when_no_wakes_and_bounded_write_calls(
    owner_root: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    conv = owner_root / "workspace" / "runtime" / "workspaces" / "ws-main" / "conversations"
    store = _open_conv_store(conv, ("t-1",))

    # 预热一次空队列检查与 runtime.db 连接作用域（模拟稳态对话回合）
    _ = store.wakes.pending()
    _ = store.wakes.planning_revision()
    repo = RuntimeRepository(owner_root / "runtime.db")

    calls: list[str] = []
    real_open = builtins.open
    real_os_open = os.open
    real_stat = os.stat
    real_lstat = os.lstat
    real_scandir = os.scandir

    def wrap(name, fn):
        def wrapped(*a, **kw):
            target = str(a[0]) if a else ""
            if str(owner_root) in target:
                calls.append(f"{name}:{Path(target).name}")
            return fn(*a, **kw)
        return wrapped

    with sqlite_connection_scope(True):
        with repo._runtime_connection():
            pass
        # 预热本作用域内的 kept_read 验证键
        _ = store.wakes.pending()
        _ = store.wakes.planning_revision()

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", wrap("open", real_open))
            mp.setattr(os, "open", wrap("os.open", real_os_open))
            mp.setattr(os, "stat", wrap("stat", real_stat))
            mp.setattr(os, "lstat", wrap("lstat", real_lstat))
            mp.setattr(os, "scandir", wrap("scandir", real_scandir))

            # 没有唤醒时：pending、按 thread 查询、WakePlanningCursor、initialize 均为 0 次文件调用
            assert store.wakes.pending() == []
            assert store.wakes.pending(thread_id="t-1") == []
            cursor = store.wakes.planning_pending_cursor()
            assert cursor.page(limit=8, deadline=time.monotonic() + 2.0) == []
            publication.initialize_task_responsibility_index(store.storage)
            assert calls == [], f"expected 0 file calls when no wakes exist, got {calls}"


def test_crash_mid_switch_and_pitfalls_d1_d2_d3(owner_root: Path, monkeypatch: pytest.MonkeyPatch):
    conv = owner_root / "conversations"
    # 先在只读作用域下模拟旧版在磁盘留下的散件（urgent 信号 + prepared 未安装信号回执）
    urgent_dir = conv / "wake_queue" / "urgent"
    dedupe_dir = conv / "wake_queue" / "dedupe"
    urgent_dir.mkdir(parents=True, exist_ok=True)
    dedupe_dir.mkdir(parents=True, exist_ok=True)

    sig_installed = {
        "wake_signal_id": "wake-legacy1",
        "thread_id": "t-1",
        "observation_id": "",
        "urgency": "urgent",
        "severity": "",
        "reason": "session_task",
        "source_agent_id": "ag-1",
        "parent_agent_id": "",
        "root_task_id": "rt-1",
        "summary": "legacy pending",
        "evidence_refs": [],
        "created_at": 10.0,
        "status": "pending",
        "handled_at": 0.0,
        "dedupe_key": "k-installed",
        "metadata": {"session_task_id": "st-1"},
    }
    (urgent_dir / "wake-legacy1.json").write_text(json.dumps(sig_installed), encoding="utf-8")
    (dedupe_dir / "t-1.k-installed.json").write_text(json.dumps({
        "schema_version": "wake_dedupe.v2",
        "thread_id": "t-1",
        "dedupe_key": "k-installed",
        "wake_signal_id": "wake-legacy1",
        "phase": "published",
        "retain_handled": False,
        "signal": sig_installed,
        "observation": None,
        "updated_at": 10.0,
    }), encoding="utf-8")

    # 坑①：没有落出信号文件的 prepared 回执仍承担待调度义务
    sig_prepared = {
        **sig_installed,
        "wake_signal_id": "wake-prep2",
        "dedupe_key": "k-prepared",
        "root_task_id": "rt-prep",
        "metadata": {"session_task_id": "st-prep"},
    }
    (dedupe_dir / "t-1.k-prepared.json").write_text(json.dumps({
        "schema_version": "wake_dedupe.v2",
        "thread_id": "t-1",
        "dedupe_key": "k-prepared",
        "wake_signal_id": "wake-prep2",
        "phase": "prepared",
        "retain_handled": False,
        "signal": sig_prepared,
        "observation": None,
        "updated_at": 11.0,
    }), encoding="utf-8")

    # 模拟提交前与提交后两次子进程强杀（os._exit(99)）
    repo_root = Path(__file__).resolve().parents[2]
    for crash_step in ("after_import", "before_unlink"):
        script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
owner = Path(sys.argv[1])
step = sys.argv[2]
kept_files.declare_writable_process()
kept_files.switch_family(owner, FAMILIES["user_wake_urgent"], _crash_hook=lambda s: os._exit(99) if s == step else None)
"""
        proc = subprocess.run([sys.executable, "-c", script, str(owner_root), crash_step], cwd=repo_root, check=False)
        assert proc.returncode == 99

    # 正常打开后恢复并完成全部导入，不丢不重
    store = _open_conv_store(conv, ("t-1",))
    assert not (urgent_dir / "wake-legacy1.json").exists()
    assert not (dedupe_dir / "t-1.k-installed.json").exists()
    assert not (dedupe_dir / "t-1.k-prepared.json").exists()

    r1, e1 = store.wakes.task_responsibility_report("t-1", "st-1")
    assert e1 is None and r1 == [{"wake_signal_id": "wake-legacy1", "phase": "published"}]

    # 验证坑①：prepared 未落信号文件仍报告 phase="prepared" 且 root_wake_pending 为 True
    r_prep, e_prep = store.wakes.task_responsibility_report("t-1", "st-prep")
    assert e_prep is None and r_prep == [{"wake_signal_id": "wake-prep2", "phase": "prepared"}]
    assert publication.root_wake_pending(store.storage, ("rt-prep",), "", 16) is True

    # 重放同键 k-prepared 会补齐信号并转为 published，不产生第二条新 ID
    replayed = store.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "urgent",
        "root_task_id": "rt-prep",
        "metadata": {"session_task_id": "st-prep"},
        "dedupe_key": "k-prepared",
    })
    assert replayed.wake_signal_id == "wake-prep2"
    r_after, e_after = store.wakes.task_responsibility_report("t-1", "st-prep")
    assert e_after is None and r_after == [{"wake_signal_id": "wake-prep2", "phase": "published"}]

    # 坑②：上一代结清后同去重键发布新一代，核对各自 wake_id 不混淆
    assert store.wakes.mark_handled("wake-legacy1", now=50.0) is not None
    gen2 = store.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "urgent",
        "root_task_id": "rt-1",
        "metadata": {"session_task_id": "st-1"},
        "dedupe_key": "k-installed",
        "retain_handled": False,
        "now": 60.0,
    })
    assert gen2.wake_signal_id != "wake-legacy1"
    r_gen2, e_gen2 = store.wakes.task_responsibility_report("t-1", "st-1")
    assert e_gen2 is None and r_gen2 == [{"wake_signal_id": gen2.wake_signal_id, "phase": "published"}]

    # 坑③：坏记录不等于零责任，重建遇到坏行保持 coverage=unknown 并报错
    bad_path = conv / "wake_queue" / "urgent" / "wake-corrupt.json"
    kept_files.write(bad_path, b"{corrupt-json")
    with pytest.raises(publication.WakeLocatorSourceUnreadableError):
        publication.advance_root_wake_index(store.storage, 16, rebuild=True)
    _, err_report = store.wakes.task_responsibility_report("t-1", "st-1")
    assert err_report is not None
    with pytest.raises(publication.WakeIndexRepairRequired):
        publication.root_wake_pending(store.storage, ("rt-1",), "", 16)


def test_export_1208_readback_v1_rebuild_and_reupgrade(owner_root: Path):
    from agent_py_agent.agent.user_space import fr_export_fc_d

    wake_1208 = _load_1208_wake_reader()
    conv = owner_root / "conversations"
    store = _open_conv_store(conv, ("t-1",))

    w_pending = store.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "urgent",
        "root_task_id": "rt-active",
        "metadata": {"session_task_id": "st-active"},
        "dedupe_key": "dk-active",
        "now": 100.0,
    })
    w_done = store.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "normal",
        "root_task_id": "rt-done",
        "metadata": {"session_task_id": "st-done"},
        "dedupe_key": "dk-done",
        "retain_handled": True,
        "now": 101.0,
    })
    store.wakes.mark_handled(w_done.wake_signal_id, now=105.0)
    assert fr_export_fc_d.count_wake_locator_state(owner_root)[0] == 4

    written = fr_export_fc_d.export_wake_state_to_1208(owner_root)
    assert len(written) == 4
    assert fr_export_fc_d.count_wake_locator_state(owner_root) == (0, 0)
    # 导回不伪造 v2 的 task_responsibility.sqlite3，交由 1208 自建 v1
    assert not (conv / "wake_queue" / "task_responsibility.sqlite3").exists()

    # 使用 1208 原版读法（只读文件模式）重建 wake-task-locators.v1 并读取待处理信号、责任报告与回执
    with kept_files.writable_process_scope(False):
        old_store = ConversationStore(conv, initialize=False)
        wake_1208._rebuild_task_index_locked(old_store.storage)
        assert (conv / "wake_queue" / "task_responsibility.sqlite3").is_file()
        pending_ids = [w.wake_signal_id for w in old_store.wakes.pending()]
        rows, err = wake_1208.task_responsibility_report(old_store.storage, "t-1", "st-active")
        r_done, err_done = wake_1208.task_responsibility_report(old_store.storage, "t-1", "st-done")
        receipt_active = wake_1208.publication_receipt(old_store.storage, "t-1", "dk-active")
        receipt_done = wake_1208.publication_receipt(old_store.storage, "t-1", "dk-done")

    assert pending_ids == [w_pending.wake_signal_id]
    assert err is None and rows == [{"wake_signal_id": w_pending.wake_signal_id, "phase": "published"}]
    assert err_done is None and r_done == []
    assert receipt_active == "pending"
    assert receipt_done == "handled"

    # 再升级回当前版本：旧文件和 v1 库自动收回 runtime.db 并删除磁盘散件与 v1 小库
    reopened = ConversationStore(conv)
    assert not (conv / "wake_queue" / "task_responsibility.sqlite3").exists()
    assert [w.wake_signal_id for w in reopened.wakes.pending()] == [w_pending.wake_signal_id]
    rows_re, err_re = reopened.wakes.task_responsibility_report("t-1", "st-active")
    assert err_re is None and rows_re == [{"wake_signal_id": w_pending.wake_signal_id, "phase": "published"}]
    assert reopened.wakes.delivery_receipt("t-1", "dk-done") == "handled"


def test_cross_process_visibility_single_consumption_cas_and_salvage(owner_root: Path):
    repo_root = Path(__file__).resolve().parents[2]
    conv = owner_root / "workspace" / "runtime" / "workspaces" / "ws-live" / "conversations"
    store = _open_conv_store(conv, ("t-1",))
    rev0 = store.wakes.planning_revision()
    assert store.wakes.pending(thread_id="t-1") == []

    # 1. 另一独立进程写唤醒：本进程 planning_revision 立即变化，WakePlanningCursor 和 pending(thread_id) 立即看见
    writer_code = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
conv = Path(sys.argv[1])
store = ConversationStore(conv, initialize=False)
sig = store.wakes.raise_signal({
    "thread_id": "t-1",
    "reason": "session_task",
    "urgency": "urgent",
    "root_task_id": "rt-xproc",
    "metadata": {"session_task_id": "st-xproc"},
    "dedupe_key": "dk-xproc",
    "now": 300.0,
})
print(sig.wake_signal_id)
kept_files.close_connections()
"""
    proc = subprocess.run(
        [sys.executable, "-c", writer_code, str(conv)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    wake_id = proc.stdout.strip().splitlines()[-1]
    rev1 = store.wakes.planning_revision()
    assert rev1 > rev0
    assert [w.wake_signal_id for w in store.wakes.pending(thread_id="t-1")] == [wake_id]
    cur = store.wakes.planning_pending_cursor()
    assert [w.wake_signal_id for w in cur.page(limit=8, deadline=time.monotonic() + 2.0)] == [wake_id]

    # 2. 两个独立子进程同时消费同一条唤醒：一条唤醒只被消费一次
    consume_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
conv = Path(sys.argv[1])
wid = sys.argv[2]
store = ConversationStore(conv, initialize=False)
res = store.wakes.mark_handled(wid, now=310.0)
print("CONSUMED" if res is not None else "NONE")
kept_files.close_connections()
"""
    p1 = subprocess.Popen([sys.executable, "-c", consume_code, str(conv), wake_id], cwd=repo_root, stdout=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", consume_code, str(conv), wake_id], cwd=repo_root, stdout=subprocess.PIPE, text=True)
    o1, _ = p1.communicate(timeout=15)
    o2, _ = p2.communicate(timeout=15)
    assert p1.returncode == 0 and p2.returncode == 0
    outcomes = sorted([o1.strip().splitlines()[-1], o2.strip().splitlines()[-1]])
    assert outcomes == ["CONSUMED", "NONE"]

    # 3. 保留 8b2cd7dc5 _read_wake_signal_entry 修复：列目录之后读取时记录已结清，返回 (False, None, None) 不算读错
    gone_path = store.storage.wake_queue_dir / "urgent" / f"{wake_id}.json"
    assert _read_wake_signal_entry(gone_path) == (False, None, None)

    # 4. 两个进程并发在 locked_json_path 修改同一条记录：revision CAS 抛 BlockingIOError
    w2 = store.wakes.raise_signal({"thread_id": "t-1", "reason": "agent_event", "urgency": "normal", "now": 320.0})
    sig_path = store.storage.wake_signal_path(w2)
    with locked_json_path(sig_path):
        rep = read_json_object_report(sig_path)
        cur_payload = rep.payload
        assert rep.load_error is None and cur_payload["wake_signal_id"] == w2.wake_signal_id
        compete_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.common.json_io import locked_json_path, read_json_object_report, write_json_file_atomic_unlocked
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
p = Path(sys.argv[1])
with locked_json_path(p):
    obj = read_json_object_report(p).payload
    obj["summary"] = "updated-by-other-proc"
    write_json_file_atomic_unlocked(p, obj)
kept_files.close_connections()
"""
        cproc = subprocess.run([sys.executable, "-c", compete_code, str(sig_path)], cwd=repo_root, check=True)
        assert cproc.returncode == 0
        with pytest.raises(BlockingIOError):
            write_json_file_atomic_unlocked(sig_path, {**cur_payload, "summary": "stale-overwrite"})

    # 5. runtime.db 索引页损坏按 rowid 抢救后，wake_* 与唤醒信号全部保留
    w3 = store.wakes.raise_signal({
        "thread_id": "t-1",
        "reason": "session_task",
        "urgency": "urgent",
        "root_task_id": "rt-salvage",
        "metadata": {"session_task_id": "st-salvage"},
        "dedupe_key": "dk-salvage",
    })
    db_path = owner_root / "runtime.db"
    kept_files.close_connections(owner_root, scope="user")
    raw_conn = sqlite3.connect(db_path)
    try:
        raw_conn.execute("INSERT INTO tasks(task_id, owner_id, created_at, updated_at) VALUES ('tk1','u1',1.0,1.0)")
        raw_conn.commit()
        raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        idx_page = raw_conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='index' AND sql IS NOT NULL LIMIT 1"
        ).fetchone()[0]
        page_size = raw_conn.execute("PRAGMA page_size").fetchone()[0]
    finally:
        raw_conn.close()
    buf = bytearray(db_path.read_bytes())
    off = (int(idx_page) - 1) * int(page_size)
    buf[off:off + 64] = b"\xff" * 64
    db_path.write_bytes(bytes(buf))

    salvage_report = recover_runtime_database(db_path, expected_identity=runtime_db_identity(db_path))
    assert salvage_report["status"] in {"recovered", "healthy"}
    rows_sal, err_sal = store.wakes.task_responsibility_report("t-1", "st-salvage")
    assert err_sal is None and rows_sal == [{"wake_signal_id": w3.wake_signal_id, "phase": "published"}]
