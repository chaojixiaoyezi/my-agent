"""R9 B7 历史追加线性化回归测试：跨路径 per-thread 互斥锁与跨进程 transcript 修订 CAS。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_messages import ConversationHistoryChanged
from agent_py_agent.agent.gateway_parts import request_context, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending


def _repo_root() -> str:
    return str(Path(__file__).resolve().parents[2])


def _spawn_child_process(tmp_path: Path, script: str, *args: str) -> subprocess.Popen[str]:
    cmd = [sys.executable]
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        cmd.extend(["-X", "gil=0"])
    cmd.extend(["-B", "-c", script, *args])
    env = {
        **os.environ,
        "PYTHONPATH": _repo_root(),
        "HOME": str(tmp_path / "child-home"),
        "MY_AGENT_HOME": str(tmp_path / "child-home"),
    }
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        env=env,
    )


@pytest.mark.parametrize("live_first", [False, True])
def test_foreground_append_and_idle_repair_overlap_single_row(tmp_path, monkeypatch, live_first):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    conversation = SimpleNamespace(thread_id=thread_id)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        conversation,
        request_id="delivery-id",
        role="assistant",
        content="terminal proof",
        assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
    )
    with GatewayHistoryLedger(store).connection() as conn:
        assert GatewayHistoryLedger(store).catch_up(conn, thread_id)

    entered = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    second_done = threading.Event()
    orig_append = store.messages.append

    def gated_append(payload, **kwargs):
        if threading.current_thread().name == "first":
            entered.set()
            assert release.wait(timeout=10)
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    def live():
        return request_history.append_gateway_conversation_message(
            agent,
            {},
            conversation,
            request_id="delivery-id",
            role="assistant",
            content="terminal proof",
            assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
        )

    def repair():
        errors: list[dict] = []
        progress: dict[str, object] = {}
        request_history.repair_gateway_conversation_messages(store, thread_id, errors, progress=progress)
        return {"errors": errors, "progress": progress}

    results: dict[int, object] = {}

    def runner(idx: int, fn):
        if idx == 2:
            second_started.set()
        try:
            results[idx] = fn()
        finally:
            if idx == 2:
                second_done.set()

    fn1, fn2 = (live, repair) if live_first else (repair, live)
    t1 = threading.Thread(name="first", target=runner, args=(1, fn1))
    t2 = threading.Thread(name="second", target=runner, args=(2, fn2))
    t1.start()
    try:
        assert entered.wait(timeout=5)
        t2.start()
        assert second_started.wait(timeout=5)
        # 第二路在同进程 per-thread 互斥锁上串行等待，不得重叠写入。
        assert not second_done.wait(timeout=0.15)
    finally:
        release.set()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert not t1.is_alive() and not t2.is_alive()

    rows = store.messages.recent(thread_id, limit=10)
    assert [row.content for row in rows] == ["terminal proof"]
    assert [row.metadata.get("gateway_request_id") for row in rows] == ["delivery-id"]
    if live_first:
        assert results[1] is True
        assert results[2]["errors"] == []
        assert results[2]["progress"]["transcript_appended"] == 0
        assert results[2]["progress"]["repairs_consumed"] == 1
    else:
        assert results[1]["errors"] == []
        assert results[1]["progress"]["transcript_appended"] == 1
        assert results[1]["progress"]["repairs_consumed"] == 1
        assert results[2] is True


def test_idle_repair_and_background_worker_do_not_duplicate(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        SimpleNamespace(thread_id=thread_id),
        request_id="req-x",
        role="assistant",
        content="reply-x",
    )
    request_history.repair_gateway_conversation_messages(store, "", [], migrate_only=True)

    entered = threading.Event()
    release = threading.Event()
    orig_append = store.messages.append

    def gated_append(payload, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=10)
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    errors_a: list[dict] = []
    progress_a: dict[str, object] = {}
    t_idle = threading.Thread(
        target=lambda: request_history.repair_gateway_conversation_messages(
            store, thread_id, errors_a, progress=progress_a
        )
    )
    worker_out: dict[str, object] = {}

    def run_worker():
        worker_out["progress"] = request_context._catch_up_history_index(store, thread_id)

    t_idle.start()
    try:
        assert entered.wait(timeout=5)
        t_worker = threading.Thread(target=run_worker)
        t_worker.start()
        t_worker.join(timeout=2.0)
        assert not t_worker.is_alive(), "background worker must try_acquire and yield immediately when busy"
        non_blocking_errors: list[dict] = []
        non_blocking_progress: dict[str, object] = {}
        request_history._repair_gateway_conversation_messages(
            store,
            thread_id,
            non_blocking_errors,
            progress=non_blocking_progress,
            blocking=False,
        )
        assert non_blocking_progress["repair_error"] is True
        assert non_blocking_progress["repair_error_code"] == "GATEWAY_HISTORY_THREAD_APPEND_BUSY"
        assert non_blocking_progress["repair_retryable"] is True
        assert non_blocking_errors[0]["transcript_side_effects"] == "not_started"
    finally:
        release.set()
    t_idle.join(timeout=15)

    worker_progress = worker_out["progress"]
    assert worker_progress["repair_error"] is True
    assert worker_progress["repair_error_code"] == "GATEWAY_HISTORY_THREAD_APPEND_BUSY"
    assert worker_progress["repair_retryable"] is True
    assert worker_progress["slice_deadline_reached"] is False
    assert worker_progress.get("transcript_appended", 0) == 0
    assert errors_a == []
    assert [m.content for m in store.messages.recent(thread_id, limit=10)] == ["reply-x"]

    # 解锁后后台 worker 重跑应直接就绪，且不再追加重复消息。
    rerun = request_context._catch_up_history_index(store, thread_id)
    assert request_history.history_repair_ready(rerun)
    assert rerun["transcript_appended"] == 0
    assert [m.content for m in store.messages.recent(thread_id, limit=10)] == ["reply-x"]


def test_two_idle_repairs_same_thread_single_append(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        SimpleNamespace(thread_id=thread_id),
        request_id="req-x",
        role="assistant",
        content="reply-x",
    )
    request_history.repair_gateway_conversation_messages(store, "", [], migrate_only=True)

    entered = threading.Event()
    release = threading.Event()
    orig_append = store.messages.append

    def gated_append(payload, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=10)
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    errors_a: list[dict] = []
    errors_b: list[dict] = []
    t1 = threading.Thread(target=lambda: request_history.repair_gateway_conversation_messages(store, thread_id, errors_a))
    t2 = threading.Thread(target=lambda: request_history.repair_gateway_conversation_messages(store, thread_id, errors_b))
    t1.start()
    try:
        assert entered.wait(timeout=5)
        t2.start()
        time.sleep(0.15)
        assert t2.is_alive()
    finally:
        release.set()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert errors_a == [] and errors_b == []
    assert [m.content for m in store.messages.recent(thread_id, limit=10)] == ["reply-x"]


def test_other_thread_not_blocked_during_repair_append(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_x = store.threads.create().thread_id
    thread_y = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        SimpleNamespace(thread_id=thread_x),
        request_id="req-x",
        role="assistant",
        content="reply-x",
    )
    entered = threading.Event()
    release = threading.Event()
    orig_append = store.messages.append

    def gated_append(payload, **kwargs):
        if payload.get("thread_id") == thread_x and not entered.is_set():
            entered.set()
            assert release.wait(timeout=10)
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    errors: list[dict] = []
    t_x = threading.Thread(
        target=lambda: request_history.repair_gateway_conversation_messages(store, thread_x, errors)
    )
    t_x.start()
    try:
        assert entered.wait(timeout=5)
        t0 = time.monotonic()
        ledger = GatewayHistoryLedger(store)
        with ledger.connection() as conn:
            assert ledger.catch_up(conn, thread_y)
        assert time.monotonic() - t0 < 0.5
    finally:
        release.set()
    t_x.join(timeout=15)
    assert errors == []
    assert [m.content for m in store.messages.recent(thread_x, limit=10)] == ["reply-x"]


@pytest.mark.parametrize("seed_initial_row", [True, False])
def test_dual_subprocess_foreground_append_cas_linearizes_exactly_once(tmp_path, seed_initial_row):
    conv_root = tmp_path / "conversations"
    store = ConversationStore(conv_root)
    thread_id = store.threads.create().thread_id
    if seed_initial_row:
        store.messages.append(
            {
                "thread_id": thread_id,
                "role": "user",
                "content": "seed",
                "metadata": {"gateway_request_id": "req-seed"},
            }
        )
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread_id)

    gate_file = tmp_path / "gate.flag"
    entered_file = tmp_path / "entered.flag"

    script_a = """
import json, sys, time
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_history

request_history.index_conversation_message = lambda *a, **k: None
conv_root, tid, entered_path, gate_path = sys.argv[1:5]
store = ConversationStore(Path(conv_root))
agent = SimpleNamespace(conversation_store=store)
orig = store.messages.append
def gated(payload, **kwargs):
    Path(entered_path).write_text("1")
    deadline = time.monotonic() + 15
    while not Path(gate_path).exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return orig(payload, **kwargs)
store.messages.append = gated
ok = request_history.append_gateway_conversation_message(
    agent, {}, SimpleNamespace(thread_id=tid),
    request_id="same-final", role="assistant", content="a single final",
    assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
)
print(json.dumps({"ok": ok}))
"""
    script_b = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_history

request_history.index_conversation_message = lambda *a, **k: None
conv_root, tid = sys.argv[1:3]
store = ConversationStore(Path(conv_root))
agent = SimpleNamespace(conversation_store=store)
ok = request_history.append_gateway_conversation_message(
    agent, {}, SimpleNamespace(thread_id=tid),
    request_id="same-final", role="assistant", content="a single final",
    assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
)
print(json.dumps({"ok": ok}))
"""

    proc_a = _spawn_child_process(tmp_path, script_a, str(conv_root), thread_id, str(entered_file), str(gate_file))
    try:
        deadline = time.monotonic() + 15
        while not entered_file.exists():
            assert time.monotonic() < deadline
            assert proc_a.poll() is None, proc_a.communicate()
            time.sleep(0.01)

        proc_b = _spawn_child_process(tmp_path, script_b, str(conv_root), thread_id)
        out_b, err_b = proc_b.communicate(timeout=15)
        assert proc_b.returncode == 0, err_b
        assert json.loads(out_b.strip()) == {"ok": True}
    finally:
        gate_file.write_text("go")

    out_a, err_a = proc_a.communicate(timeout=15)
    assert proc_a.returncode == 0, err_a
    assert json.loads(out_a.strip()) == {"ok": True}

    rows = ConversationStore(conv_root).messages.recent(thread_id, limit=10)
    finals = [row for row in rows if row.metadata.get("gateway_request_id") == "same-final"]
    assert len(finals) == 1
    assert finals[0].content == "a single final"


@pytest.mark.parametrize("same_identity", [True, False])
def test_dual_subprocess_repair_vs_foreground_cas_recovers_without_duplication(tmp_path, same_identity):
    conv_root = tmp_path / "conversations"
    store = ConversationStore(conv_root)
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        SimpleNamespace(thread_id=thread_id),
        request_id="req-repair",
        role="assistant",
        content="from-repair",
        assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
    )
    request_history.repair_gateway_conversation_messages(store, "", [], migrate_only=True)

    entered_file = tmp_path / "entered_repair.flag"
    gate_file = tmp_path / "gate_repair.flag"

    script_repair = """
import json, sys, time
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_history

request_history.index_conversation_message = lambda *a, **k: None
conv_root, tid, entered_path, gate_path = sys.argv[1:5]
store = ConversationStore(Path(conv_root))
orig = store.messages.append
called = {"n": 0}
def gated(payload, **kwargs):
    called["n"] += 1
    if called["n"] == 1:
        Path(entered_path).write_text("1")
        deadline = time.monotonic() + 15
        while not Path(gate_path).exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
    return orig(payload, **kwargs)
store.messages.append = gated
errors = []
progress = {}
request_history.repair_gateway_conversation_messages(store, tid, errors, progress=progress)
print(json.dumps({"errors": errors, "progress": progress}))
"""
    fg_req_id = "req-repair" if same_identity else "req-live-other"
    fg_content = "from-repair" if same_identity else "from-live"
    script_fg = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_history

request_history.index_conversation_message = lambda *a, **k: None
conv_root, tid, req_id, content = sys.argv[1:5]
store = ConversationStore(Path(conv_root))
agent = SimpleNamespace(conversation_store=store)
ok = request_history.append_gateway_conversation_message(
    agent, {}, SimpleNamespace(thread_id=tid),
    request_id=req_id, role="assistant", content=content,
    assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
)
print(json.dumps({"ok": ok}))
"""

    proc_rep = _spawn_child_process(
        tmp_path, script_repair, str(conv_root), thread_id, str(entered_file), str(gate_file)
    )
    try:
        deadline = time.monotonic() + 15
        while not entered_file.exists():
            assert time.monotonic() < deadline
            assert proc_rep.poll() is None, proc_rep.communicate()
            time.sleep(0.01)

        proc_fg = _spawn_child_process(tmp_path, script_fg, str(conv_root), thread_id, fg_req_id, fg_content)
        out_fg, err_fg = proc_fg.communicate(timeout=15)
        assert proc_fg.returncode == 0, err_fg
        assert json.loads(out_fg.strip()) == {"ok": True}
    finally:
        gate_file.write_text("go")

    out_rep, err_rep = proc_rep.communicate(timeout=15)
    assert proc_rep.returncode == 0, err_rep
    rep_res = json.loads(out_rep.strip())
    assert rep_res["errors"] == []
    assert rep_res["progress"]["repairs_consumed"] == 1
    assert rep_res["progress"]["repairs_remaining"] is False

    rows = ConversationStore(conv_root).messages.recent(thread_id, limit=10)
    if same_identity:
        assert rep_res["progress"]["transcript_appended"] == 0
        assert [row.content for row in rows] == ["from-repair"]
    else:
        assert rep_res["progress"]["transcript_appended"] == 1
        assert [row.content for row in rows] == ["from-live", "from-repair"]


def test_repair_post_append_fault_and_cas_exhaustion_preserve_row_without_duplicate(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent,
        {},
        SimpleNamespace(thread_id=thread_id),
        request_id="req-cas-exhaust",
        role="assistant",
        content="resilient-reply",
        assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
    )
    request_history.repair_gateway_conversation_messages(store, "", [], migrate_only=True)

    # 1. 连续 3 次 CAS 冲突耗尽：绝不删除 repairs 行，报 retryable 且无副作用。
    orig_append = store.messages.append
    cas_calls = {"n": 0}

    def always_collide(payload, **kwargs):
        cas_calls["n"] += 1
        orig_append({"thread_id": thread_id, "role": "user", "content": f"interfering-{cas_calls['n']}"})
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", always_collide)
    errors: list[dict] = []
    progress: dict[str, object] = {}
    request_history.repair_gateway_conversation_messages(store, thread_id, errors, progress=progress)
    assert cas_calls["n"] == 3
    assert progress["repair_error"] is True
    assert progress["repair_error_code"] == "GATEWAY_HISTORY_CAS_RETRY_EXHAUSTED"
    assert progress["repair_retryable"] is True
    assert progress["repairs_consumed"] == 0
    assert errors[0]["transcript_side_effects"] == "not_started"
    with GatewayHistoryLedger(store).connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM repairs WHERE thread=?", (thread_id,)).fetchone()[0] == 1

    # 2. append 后在 DELETE FROM repairs 前崩溃：下次重放按 matches 去重并安全消费，不重复写 transcript。
    def fail_after_append(payload, **kwargs):
        orig_append(payload, **kwargs)
        raise OSError("post-append crash before repair delete")

    monkeypatch.setattr(store.messages, "append", fail_after_append)
    crash_errors: list[dict] = []
    crash_progress: dict[str, object] = {}
    request_history.repair_gateway_conversation_messages(
        store, thread_id, crash_errors, progress=crash_progress
    )
    assert crash_progress["repair_error"] is True
    assert crash_errors[0]["transcript_side_effects"] == "unknown"

    monkeypatch.setattr(store.messages, "append", orig_append)
    final_errors: list[dict] = []
    final_progress: dict[str, object] = {}
    request_history.repair_gateway_conversation_messages(
        store, thread_id, final_errors, progress=final_progress
    )
    assert final_errors == []
    assert final_progress["transcript_appended"] == 0
    assert final_progress["repairs_consumed"] == 1
    assert final_progress["repairs_remaining"] is False
    rows = store.messages.recent(thread_id, limit=20)
    assert [row.content for row in rows if row.metadata.get("gateway_request_id") == "req-cas-exhaust"] == [
        "resilient-reply"
    ]


def test_foreground_cas_exhaustion_and_deferred_user_conflict_contracts(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread_id)

    orig_append = store.messages.append

    def collide_every_time(payload, **kwargs):
        if kwargs.get("expected_history_revision") is not None:
            orig_append({"thread_id": thread_id, "role": "user", "content": "external-bump"})
            raise ConversationHistoryChanged("simulated concurrent external write")
        return orig_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", collide_every_time)

    # 非首条回复在 3 次 CAS 碰撞后安全返回 False（供上层走 repair），不写重复正文。
    ok = request_history.append_gateway_conversation_message(
        agent,
        {},
        SimpleNamespace(thread_id=thread_id),
        request_id="req-fg-exhaust",
        role="assistant",
        content="should-defer",
        assistant_turn=request_history.GatewayAssistantTurn(end_reason="completed"),
    )
    assert ok is False
    assert all(
        row.content != "should-defer" for row in store.messages.recent(thread_id, limit=20)
    )

    # defer_index_pending=True 时即使 conversation.history_revision 为 None，也必须以 CAS 护航并抛出准备中。
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread_id)
    with pytest.raises(GatewayHistoryPreparationPending) as pending:
        request_history.append_gateway_conversation_message(
            agent,
            {"id": "req-user"},
            SimpleNamespace(thread_id=thread_id, history_revision=None),
            request_id="req-user",
            role="user",
            content="deferred-user",
            defer_index_pending=True,
        )
    assert pending.value.progress["preflight_reason"] == "canonical_history_changed"
    assert all(
        row.content != "deferred-user" for row in store.messages.recent(thread_id, limit=20)
    )
