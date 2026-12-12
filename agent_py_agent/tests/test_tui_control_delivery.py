# LLM: 使用原 outbox 和回执实现，显示回调与持久删除须分别等待真实证据。
# 模块用途: 检验控制投递的持久化、重启和终态合同。
from __future__ import annotations

import json
import random
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from queue import Queue
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
from agent_py_agent.cli.chat_parts.tui_control_delivery import (
    TuiControlOperationEntry,
    TuiControlOperationReconciler,
    _lane_entries,
    tui_control_operation_outbox_path,
)
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime, TuiTurnSummary


def _reconciler(tmp_path, *, submit, status, callbacks=None):
    events = callbacks if callbacks is not None else []
    stop_event = threading.Event()
    stop_event.set()
    return TuiControlOperationReconciler(
        path=tmp_path / "control-outbox.json",
        submit=submit,
        status=status,
        on_restore=lambda entry: events.append(("restore", entry.message_id)),
        on_complete=lambda entry, result: events.append(
            ("complete", entry.message_id, result.operation_id)
        ),
        on_terminal_unknown=lambda entry, result: events.append(
            ("unknown", entry.message_id, result.operation_id)
        ),
        on_conflict=lambda entry: events.append(("conflict", entry.message_id)),
        on_error=lambda error: events.append(("error", type(error).__name__)),
        stop_event=stop_event,
        initial_delay=0.01,
        maximum_delay=0.02,
    )


def test_control_outbox_persists_before_transport_and_rejects_identity_drift(tmp_path) -> None:
    calls: list[str] = []
    reconciler = _reconciler(
        tmp_path,
        submit=lambda entry: calls.append(entry.message_id),
        status=lambda operation_id: calls.append(operation_id),
    )
    entry = TuiControlOperationEntry(
        message_id="control-one",
        command_text="/btw 先核对证据",
        command_kind="steer",
        expected_turn_id="turn-a",
    )

    reconciler.enqueue(entry)

    assert calls == []
    payload = json.loads((tmp_path / "control-outbox.json").read_text(encoding="utf-8"))
    assert payload["entries"]["control-one"]["expected_turn_id"] == "turn-a"
    with pytest.raises(ValueError, match="different input"):
        reconciler.enqueue(
            TuiControlOperationEntry(
                message_id="control-one",
                command_text="/btw 换成另一条内容",
                command_kind="steer",
                expected_turn_id="turn-a",
            )
        )


@pytest.mark.parametrize("exit_error", [None, EOFError, KeyboardInterrupt])
def test_tui_exit_drains_steer_and_stop_while_gateway_is_busy(tmp_path, monkeypatch, exit_error) -> None:
    from agent_py_agent.cli.chat_parts import tui, tui_control_delivery

    gateway_busy = threading.Event()
    release_gateway = threading.Event()
    save_started = threading.Event()
    steer = TuiControlOperationEntry("test-steer", "/btw 检查剩余结果", "steer", expected_turn_id="turn-a")
    stop = TuiControlOperationEntry("test-stop", "/stop", "stop")
    saved = []
    diagnostics = []

    def submit(entry):
        assert entry.message_id == "older-control"
        gateway_busy.set()
        assert release_gateway.wait(10)
        return ConversationControlResult(entry.command_kind, True, "完成", control_state="completed")

    reconciler = _reconciler(tmp_path, submit=submit, status=lambda _operation: None)
    reconciler.stop_event.clear()
    reconciler.enqueue(TuiControlOperationEntry("older-control", "/compact", "compact"))
    assert gateway_busy.wait(3)
    write = tui_control_delivery.write_json_file_atomic

    def controlled_write(path, payload, **kwargs):
        if steer.message_id in payload["entries"] and stop.message_id not in payload["entries"]:
            save_started.set()
            assert reconciler.stop_event.wait(3)
        if steer.message_id in payload["entries"]:
            assert kwargs["durability"] == "state"
        return write(path, payload, **kwargs)

    monkeypatch.setattr(tui_control_delivery, "write_json_file_atomic", controlled_write)
    monkeypatch.setattr(tui, "patch_stdout", nullcontext)
    monkeypatch.setattr(tui, "_cprint", diagnostics.append)

    def run(**_kwargs):
        for entry in (steer, stop):
            reconciler.enqueue_background(entry, lambda persisted: saved.append(persisted.message_id))
        assert save_started.wait(3)
        if exit_error is not None:
            raise exit_error()
        return 0

    app = SimpleNamespace(run=run, _my_agent_control_params=SimpleNamespace(control_operation_reconciler=reconciler))
    ctx = tui.TuiLoopContext(app, threading.Event(), reconciler.stop_event,
                             SimpleNamespace(touch_session=lambda *_args, **_kwargs: None), "exit-save")
    try:
        assert tui._run_tui_loop(ctx) == 0
        assert saved == [steer.message_id, stop.message_id]
        payload = json.loads(reconciler.path.read_text(encoding="utf-8"))
        assert payload["schema_version"] == "tui_control_operation_outbox.v1"
        assert payload["entries"][steer.message_id]["command_text"] == steer.command_text
        assert payload["entries"][stop.message_id]["command_text"] == stop.command_text
        with pytest.raises(RuntimeError, match="已停止接收"):
            reconciler.enqueue_background(stop)
        assert not any("未保存" in text or "保存结果未确认" in text for text in diagnostics)
    finally:
        release_gateway.set()
        reconciler._worker.join(3)


def test_control_save_failure_stays_same_id_and_reports_exact_outcome(tmp_path, monkeypatch) -> None:
    from agent_py_agent.cli.chat_parts import tui, tui_control_delivery
    from agent_py_agent.cli.chat_parts.tui_setting_enqueue import SettingPersistencePaused

    attempts = []
    diagnostics = []
    paused = threading.Event()
    entry = TuiControlOperationEntry("test-stop", "/stop", "stop")
    reconciler = _reconciler(tmp_path, submit=lambda _entry: None, status=lambda _operation: None)
    reconciler.stop_event.clear()
    write = tui_control_delivery.write_json_file_atomic

    def unconfirmed_write(path, payload, **kwargs):
        attempts.append(tuple(payload["entries"]))
        if len(attempts) == 1:
            write(path, payload, **kwargs)
        raise OSError("目录同步失败")

    def report(error):
        if isinstance(error, SettingPersistencePaused):
            paused.set()

    monkeypatch.setattr(tui_control_delivery, "write_json_file_atomic", unconfirmed_write)
    monkeypatch.setattr(tui, "_cprint", diagnostics.append)
    reconciler.on_error = report
    saved = []
    reconciler.enqueue_background(entry, saved.append)
    try:
        assert paused.wait(3)
        assert not reconciler._claim_entry(entry.message_id)
    finally:
        reconciler.stop_event.set()
        tui._drain_tui_control_saves(SimpleNamespace(
            _my_agent_control_params=SimpleNamespace(control_operation_reconciler=reconciler),
        ))
    assert saved == []
    assert attempts == [(entry.message_id,)] * 6
    notice, = diagnostics
    assert "保存结果未确认（OSError，消息号 test-stop）" in notice
    assert json.loads(notice.split("原命令 ", 1)[1]) == entry.command_text


def test_control_exit_timeout_distinguishes_inflight_and_unstarted_saves(tmp_path, monkeypatch) -> None:
    from agent_py_agent.cli.chat_parts import tui_control_delivery

    write_started = threading.Event()
    release_write = threading.Event()
    writes = []
    stop = TuiControlOperationEntry("stop-stalled", "/stop", "stop")
    steer = TuiControlOperationEntry("steer-waiting", "/btw 原消息", "steer", expected_turn_id="turn-a")
    reconciler = _reconciler(tmp_path, submit=lambda _entry: None, status=lambda _operation: None)
    reconciler.stop_event.clear()
    write = tui_control_delivery.write_json_file_atomic

    def stalled_write(path, payload, **kwargs):
        writes.append(tuple(payload["entries"]))
        write_started.set()
        assert release_write.wait(3)
        return write(path, payload, **kwargs)

    monkeypatch.setattr(tui_control_delivery, "write_json_file_atomic", stalled_write)
    reconciler.enqueue_background(stop)
    assert write_started.wait(3)
    reconciler.enqueue_background(steer)
    try:
        reconciler.stop_event.set()
        failed = reconciler._setting_enqueuer.close_and_drain(timeout=0)
        assert [(failure.entry, failure.effect_outcome) for failure in failed] == [
            (stop, "unknown"), (steer, "not_started"),
        ]
    finally:
        release_write.set()
        reconciler._setting_enqueuer.worker.join(3)
    assert writes == [(stop.message_id,)]


def test_reopened_stop_proves_the_same_durable_row_before_first_post(tmp_path, monkeypatch) -> None:
    from agent_py_agent.cli.chat_parts import tui_control_delivery

    entry = TuiControlOperationEntry("reopened-stop", "/stop", "stop")
    first = _reconciler(tmp_path, submit=lambda _entry: None, status=lambda _operation: None)
    first.enqueue(entry)
    submitted = []

    def submit(saved):
        submitted.append(saved.message_id)
        return ConversationControlResult("stop", True, "完成", control_state="completed")

    restarted = _reconciler(tmp_path, submit=submit, status=lambda _operation: None)
    original = tui_control_delivery.reaffirm_durable_commit
    confirmations = []

    def reaffirm(path, phase):
        confirmations.append((path, phase))
        if len(confirmations) == 1:
            raise OSError("目录同步失败")
        return original(path, phase)

    monkeypatch.setattr(tui_control_delivery, "reaffirm_durable_commit", reaffirm)
    with pytest.raises(OSError, match="目录同步失败"):
        restarted._reconcile_one(entry)
    assert submitted == []
    assert set(restarted._read_entries()) == {entry.message_id}
    restarted._reconcile_one(entry)
    assert confirmations == [(restarted.path, "state")] * 2
    assert submitted == [entry.message_id]
    assert restarted._read_entries() == {}


def _thread_bound_model():
    return TuiControlOperationEntry(
        "pending-model", "/model profile-a", "model",
        model_payload={"profile_id": "profile-a", "expected_revision": 0, "expected_thread_id": "thread-a"},
    )


def _check_1203_model_payload(row):
    # b08b41e85 的 from_dict 对嵌套 model_payload 使用严格白名单。
    data = row.get("model_payload")
    if data is not None and (
        not isinstance(data, dict) or set(data) - {"profile_id", "expected_revision"}
        or row["command_kind"] != "model" or row["command_text"] != f"/model {data.get('profile_id')}"
        or not isinstance(data.get("profile_id"), str)
    ):
        raise ValueError("TUI model selection input is invalid")


def test_thread_bound_outbox_survives_1203_stop_rewrite_and_replays_exact_input(tmp_path):
    sent = []

    def submit(entry):
        sent.append(entry)
        return ConversationControlResult(entry.command_kind, True, "done", control_state="completed")

    reconciler = _reconciler(tmp_path, submit=submit, status=lambda _: pytest.fail("unexpected GET"))
    legacy_model = TuiControlOperationEntry(
        "legacy-model", "/model profile-b", "model",
        model_payload={"profile_id": "profile-b", "expected_revision": 1},
    )
    reconciler.enqueue(legacy_model)
    model = _thread_bound_model()
    reconciler.enqueue(model)
    with pytest.raises(ValueError, match="selection input"):
        _check_1203_model_payload(model.to_dict())

    original = json.loads(reconciler.path.read_text())
    assert original["schema_version"] == "tui_control_operation_outbox.v1"
    assert set(original["entries"]) == {legacy_model.message_id}
    for row in original["entries"].values():
        _check_1203_model_payload(row)

    # 模拟 1203 读取 v1 后入队 /stop，再完成该行并重写 v1。
    stop = TuiControlOperationEntry("rollback-stop", "/stop", "stop", expected_turn_id="turn-a")
    original["entries"][stop.message_id] = stop.to_dict()
    reconciler.path.write_text(json.dumps(original))
    rolled_back = json.loads(reconciler.path.read_text())
    for row in rolled_back["entries"].values():
        _check_1203_model_payload(row)
    submit(TuiControlOperationEntry.from_dict(rolled_back["entries"].pop(stop.message_id)))
    reconciler.path.write_text(json.dumps(rolled_back))

    restarted = _reconciler(tmp_path, submit=submit, status=lambda _: pytest.fail("unexpected GET"))
    pending = restarted._read_entries()
    assert set(pending) == {legacy_model.message_id, model.message_id}
    restarted._reconcile_one(pending[model.message_id])
    assert sent == [stop, replace(model, sequence=2)]
    assert restarted.path.read_text() == json.dumps(rolled_back)


def test_polluted_outbox_resumes_migration_after_v1_write_error(tmp_path, monkeypatch):
    model = replace(_thread_bound_model(), sequence=5, operation_id="original-operation", attempts=3)
    stop = TuiControlOperationEntry("old-stop", "/stop", "stop")
    original = {"schema_version": "tui_control_operation_outbox.v1", "entries": {
        entry.message_id: entry.to_dict() for entry in (model, stop)
    }}
    path = tmp_path / "control-outbox.json"
    path.write_text(json.dumps(original))
    errors = []
    writer = TuiControlOperationReconciler._write_outbox

    def fail_legacy_write(destination, schema, entries, *, durability=""):
        if destination == path:
            raise OSError("interrupted v1 rewrite")
        writer(destination, schema, entries, durability=durability)

    with monkeypatch.context() as patch:
        patch.setattr(TuiControlOperationReconciler, "_write_outbox", staticmethod(fail_legacy_write))
        _reconciler(tmp_path, submit=None, status=None, callbacks=errors)
    assert errors == [("error", "OSError")]
    assert json.loads(path.read_text()) == original

    polled = []

    def status(operation_id):
        polled.append(operation_id)
        return ConversationControlResult("model", True, "done", control_state="completed")

    restarted = _reconciler(tmp_path, submit=lambda _: pytest.fail("unexpected POST"), status=status)
    assert restarted._read_entries() == {model.message_id: model, stop.message_id: stop}
    assert set(json.loads(path.read_text())["entries"]) == {stop.message_id}
    restarted._reconcile_one(model)
    assert polled == [model.operation_id]
    assert restarted._read_entries() == {stop.message_id: stop}


def test_control_outbox_publishes_start_after_persist_and_before_dispatch(tmp_path) -> None:
    reconciler = _reconciler(
        tmp_path,
        submit=lambda _entry: pytest.fail("stopped worker must not submit"),
        status=lambda _operation_id: pytest.fail("stopped worker must not poll"),
    )
    entry = TuiControlOperationEntry(
        message_id="control-compact-order",
        command_text="/compact",
        command_kind="compact",
    )
    order: list[str] = []

    def on_persisted(persisted: TuiControlOperationEntry) -> None:
        payload = json.loads(
            (tmp_path / "control-outbox.json").read_text(encoding="utf-8")
        )
        assert persisted.message_id in payload["entries"]
        order.append("start")

    def ensure_worker_started() -> None:
        assert order == ["start"]
        order.append("dispatch")

    reconciler._ensure_worker_started = ensure_worker_started  # type: ignore[method-assign]
    reconciler.enqueue(entry, on_persisted_before_dispatch=on_persisted)

    assert order == ["start", "dispatch"]


# 函数用途: 检验快速压缩收口显示且最终删除原持久消息。
def test_control_outbox_fast_compact_receipt_closes_started_block(tmp_path) -> None:
    runtime = TuiRuntime("control-compact-fast-worker")
    completed = threading.Event()
    stop_event = threading.Event()
    errors: list[BaseException] = []

    def on_complete(
        entry: TuiControlOperationEntry,
        _result: ConversationControlResult,
    ) -> None:
        runtime.publish_manual_compact_terminal(entry.message_id, succeeded=True)
        completed.set()

    reconciler = TuiControlOperationReconciler(
        path=tmp_path / "control-outbox.json",
        submit=lambda _entry: ConversationControlResult(
            "compact",
            True,
            "done",
            operation_id="gwctl-fast",
            control_state="completed",
        ),
        status=lambda _operation_id: pytest.fail("completed submit must not poll"),
        on_restore=lambda _entry: None,
        on_complete=on_complete,
        on_terminal_unknown=lambda _entry, _result: None,
        on_conflict=lambda _entry: None,
        on_error=errors.append,
        stop_event=stop_event,
        initial_delay=0.01,
        maximum_delay=0.02,
    )
    entry = TuiControlOperationEntry(
        message_id="control-compact-fast",
        command_text="/compact",
        command_kind="compact",
    )
    reconciler.enqueue(
        entry,
        on_persisted_before_dispatch=lambda persisted: (
            runtime.publish_manual_compact_started(persisted.message_id)
        ),
    )

    assert completed.wait(1.0)
    stop_event.set()
    reconciler._wake.set()
    # 等待原 worker 在回调之后真正退出，保留下方原始空 outbox 断言。
    assert reconciler._worker is not None
    reconciler._worker.join(timeout=1.0)
    assert not reconciler._worker.is_alive()
    snapshot = runtime.store.snapshot()
    assert snapshot.active_blocks == ()
    assert all(
        item.get("code") != "COMPACT_TERMINAL_WITHOUT_START"
        for item in snapshot.diagnostics
    )
    assert reconciler._read_entries() == {}
    assert errors == []


def test_terminal_receipt_removes_outbox_when_display_callback_fails(tmp_path) -> None:
    errors: list[BaseException] = []
    reconciler = _reconciler(
        tmp_path,
        submit=lambda _entry: ConversationControlResult(
            "compact",
            True,
            "done",
            operation_id="gwctl-display-failure",
            control_state="completed",
        ),
        status=lambda _operation_id: pytest.fail("completed submit must not poll"),
        callbacks=errors,
    )
    reconciler.on_complete = lambda _entry, _result: (_ for _ in ()).throw(
        RuntimeError("redraw failed")
    )
    reconciler.on_error = errors.append
    entry = TuiControlOperationEntry(
        message_id="control-display-failure",
        command_text="/compact",
        command_kind="compact",
    )
    reconciler.enqueue(entry)

    reconciler._reconcile_one(entry)

    assert reconciler._read_entries() == {}
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)


def test_exact_compact_stop_dispatches_while_compact_post_is_blocked(tmp_path) -> None:
    compact_entered = threading.Event()
    compact_release = threading.Event()
    stop_sent = threading.Event()
    stop_completed = threading.Event()
    completed: list[str] = []
    stop_event = threading.Event()

    def submit(entry: TuiControlOperationEntry) -> ConversationControlResult:
        if entry.command_kind == "compact":
            compact_entered.set()
            assert compact_release.wait(timeout=2)
            return ConversationControlResult(
                "compact",
                False,
                "interrupted",
                operation_id="gwctl-compact-blocked",
                control_state="completed",
                error_code="COMPACT_INTERRUPTED",
            )
        stop_sent.set()
        return ConversationControlResult(
            "stop",
            True,
            "stopping",
            operation_id="gwctl-stop-urgent",
            control_state="completed",
        )

    def on_complete(entry: TuiControlOperationEntry, _result: ConversationControlResult) -> None:
        completed.append(entry.command_kind)
        if entry.command_kind == "stop":
            stop_completed.set()

    reconciler = TuiControlOperationReconciler(
        path=tmp_path / "control-outbox.json",
        submit=submit,
        status=lambda _operation_id: pytest.fail("submit completes in one response"),
        on_restore=lambda _entry: None,
        on_complete=on_complete,
        on_terminal_unknown=lambda _entry, _result: None,
        on_conflict=lambda _entry: None,
        on_error=lambda error: pytest.fail(str(error)),
        stop_event=stop_event,
        initial_delay=0.01,
        maximum_delay=0.02,
    )
    reconciler.enqueue(
        TuiControlOperationEntry(
            message_id="control-compact-blocked",
            command_text="/compact",
            command_kind="compact",
        )
    )
    assert compact_entered.wait(timeout=1)

    reconciler.enqueue(
        TuiControlOperationEntry(
            message_id="control-stop-urgent",
            command_text="/stop",
            command_kind="stop",
            target_control_message_id="control-compact-blocked",
        )
    )

    assert stop_sent.wait(timeout=0.5)
    # 提交开始早于展示回调；两个证明都须在释放仍阻塞的 Compact 前成立。
    assert stop_completed.wait(timeout=0.5)
    assert completed == ["stop"]
    compact_release.set()
    deadline = time.monotonic() + 5
    while ("compact" not in completed or reconciler._read_entries()) and time.monotonic() < deadline:
        time.sleep(0.01)
    stop_event.set()
    reconciler._wake.set()
    assert sorted(completed) == ["compact", "stop"]
    assert reconciler._read_entries() == {}


def test_control_outbox_switches_to_get_only_after_operation_id(tmp_path) -> None:
    submits: list[str] = []
    statuses: list[str] = []
    events: list[tuple[str, ...]] = []

    def submit(entry):
        submits.append(entry.message_id)
        return ConversationControlResult(
            "steer",
            True,
            "等待投递确认",
            request_id="turn-a",
            delivery_status="unknown",
            operation_id="gwctl-one",
            control_state="completed",
        )

    def status(operation_id):
        statuses.append(operation_id)
        return ConversationControlResult(
            "steer",
            True,
            "已投递",
            request_id="turn-a",
            delivery_status="accepted",
            operation_id=operation_id,
            control_state="completed",
        )

    reconciler = _reconciler(
        tmp_path,
        submit=submit,
        status=status,
        callbacks=events,
    )
    entry = TuiControlOperationEntry(
        message_id="control-one",
        command_text="/btw 先核对证据",
        command_kind="steer",
        expected_turn_id="turn-a",
    )
    reconciler.enqueue(entry)

    reconciler._reconcile_one(entry)
    stored = reconciler._read_entries()["control-one"]
    assert stored.operation_id == "gwctl-one"
    assert submits == ["control-one"]
    assert statuses == []

    reconciler._reconcile_one(stored)

    assert submits == ["control-one"]
    assert statuses == ["gwctl-one"]
    assert reconciler._read_entries() == {}
    assert events == [("error", "RuntimeError"), ("complete", "control-one", "gwctl-one")]


def test_control_outbox_terminal_unknown_is_not_reposted(tmp_path) -> None:
    events: list[tuple[str, ...]] = []
    submit_calls: list[str] = []

    def submit(entry):
        submit_calls.append(entry.message_id)
        return ConversationControlResult(
            "compact",
            False,
            "副作用是否发生无法确认",
            operation_id="gwctl-unknown",
            control_state="terminal_unknown",
        )

    reconciler = _reconciler(
        tmp_path,
        submit=submit,
        status=lambda _operation_id: pytest.fail("terminal receipt must not be polled"),
        callbacks=events,
    )
    entry = TuiControlOperationEntry(
        message_id="control-compact",
        command_text="/compact 保留未完成事项",
        command_kind="compact",
    )
    reconciler.enqueue(entry)

    reconciler._reconcile_one(entry)

    assert submit_calls == ["control-compact"]
    assert reconciler._read_entries() == {}
    assert events == [("unknown", "control-compact", "gwctl-unknown")]


def test_btw_terminal_unknown_keeps_get_only_reconciliation(tmp_path) -> None:
    submits: list[str] = []
    statuses: list[str] = []
    events: list[tuple[str, ...]] = []

    def submit(entry):
        submits.append(entry.message_id)
        return ConversationControlResult(
            "steer",
            False,
            "effect boundary unknown",
            request_id="turn-a",
            delivery_status="unknown",
            operation_id="gwctl-steer",
            control_state="terminal_unknown",
        )

    def status(operation_id):
        statuses.append(operation_id)
        return ConversationControlResult(
            "steer",
            True,
            "accepted",
            request_id="turn-a",
            delivery_status="accepted",
            operation_id=operation_id,
            control_state="completed",
        )

    reconciler = _reconciler(
        tmp_path,
        submit=submit,
        status=status,
        callbacks=events,
    )
    entry = TuiControlOperationEntry(
        message_id="control-steer",
        command_text="/btw 继续核对",
        command_kind="steer",
        expected_turn_id="turn-a",
    )
    reconciler.enqueue(entry)

    reconciler._reconcile_one(entry)
    stored = reconciler._read_entries()["control-steer"]
    assert stored.operation_id == "gwctl-steer"
    assert submits == ["control-steer"]
    assert events == [("error", "RuntimeError")]

    reconciler._reconcile_one(stored)

    assert submits == ["control-steer"]
    assert statuses == ["gwctl-steer"]
    assert reconciler._read_entries() == {}
    assert events == [("error", "RuntimeError"), ("complete", "control-steer", "gwctl-steer")]


def test_control_outbox_restart_restores_exact_pending_row(tmp_path) -> None:
    path = tmp_path / "control-outbox.json"
    first = _reconciler(tmp_path, submit=lambda _entry: None, status=lambda _id: None)
    first.enqueue(
        TuiControlOperationEntry(
            message_id="control-stop",
            command_text="/stop",
            command_kind="stop",
            expected_turn_id="turn-stop",
            operation_id="gwctl-stop",
        )
    )
    restored: list[tuple[str, ...]] = []
    stop_event = threading.Event()
    stop_event.set()

    TuiControlOperationReconciler(
        path=path,
        submit=lambda _entry: pytest.fail("constructor must not submit"),
        status=lambda _id: pytest.fail("constructor must not poll"),
        on_restore=lambda entry: restored.append(
            (entry.message_id, entry.expected_turn_id, entry.operation_id)
        ),
        on_complete=lambda _entry, _result: None,
        on_terminal_unknown=lambda _entry, _result: None,
        on_conflict=lambda _entry: None,
        on_error=lambda error: pytest.fail(str(error)),
        stop_event=stop_event,
        initial_delay=0.01,
        maximum_delay=0.02,
    )

    assert restored == [("control-stop", "turn-stop", "gwctl-stop")]



@pytest.mark.parametrize("failure", [500, 429, ConnectionRefusedError])
def test_status_transport_failure_has_one_attempt_and_no_restore(tmp_path, failure):
    events = []
    calls = []

    def submit(entry):
        calls.append(entry.message_id)
        if failure is ConnectionRefusedError:
            raise ConnectionRefusedError
        return ConversationControlResult(
            "status", False, f"HTTP {failure}", control_state="transport_unknown"
        )

    reconciler = _reconciler(
        tmp_path, submit=submit, status=lambda _: pytest.fail("unexpected GET"), callbacks=events
    )
    entry = TuiControlOperationEntry("status-now", "/status", "status")
    reconciler.enqueue(entry)
    reconciler._reconcile_one(entry)
    reconciler._reconcile_one(entry)

    assert calls == [entry.message_id]
    assert events == [("unknown", entry.message_id, "")]
    assert reconciler._read_entries() == {}

    stale = replace(entry, message_id="status-stale")
    reconciler.enqueue(stale)
    reconciler.enqueue(TuiControlOperationEntry("stop-keep", "/stop", "stop"))
    reopened = _reconciler(tmp_path, submit=submit, status=lambda _: None, callbacks=events)
    assert list(reopened._read_entries()) == ["stop-keep"]
    assert events == [("unknown", entry.message_id, ""), ("restore", "stop-keep")]
    assert calls == [entry.message_id]
    assert reopened._status_entries() == []
    assert [row.message_id for row in reconciler._status_entries()] == [stale.message_id]
    reconciler._reconcile_one(stale)
    assert calls == [entry.message_id, stale.message_id]


@pytest.mark.parametrize("first_kind", ["status", "stop"])
def test_status_and_write_dispatch_independently(tmp_path, first_kind):
    second_kind = "stop" if first_kind == "status" else "status"
    started = threading.Event()
    release = threading.Event()
    completed = Queue()

    def submit(entry):
        if entry.command_kind == first_kind:
            started.set()
            assert release.wait(3)
        return ConversationControlResult(entry.command_kind, True, "完成", control_state="completed")

    reconciler = _reconciler(tmp_path, submit=submit, status=lambda _: None)
    reconciler.on_complete = lambda entry, _: completed.put(entry.command_kind)
    reconciler.stop_event.clear()
    try:
        reconciler.enqueue(TuiControlOperationEntry("first", f"/{first_kind}", first_kind))
        assert started.wait(2)
        reconciler.enqueue(TuiControlOperationEntry("second", f"/{second_kind}", second_kind))
        assert completed.get(timeout=2) == second_kind
        release.set()
        assert completed.get(timeout=2) == first_kind
    finally:
        release.set()
        reconciler.stop_event.set()
        for worker in (reconciler._worker, reconciler._settings_worker, reconciler._status_worker):
            if worker is not None:
                worker.join(timeout=2)


def test_general_write_post_order_survives_backoff_and_random_ids(tmp_path):
    ids = random.Random(20261204)
    calls = []
    events = []

    def submit(entry):
        calls.append(entry.command_kind)
        if entry.command_kind == "stop" and entry.attempts < 2:
            return ConversationControlResult("stop", False, "HTTP 429", control_state="transport_unknown")
        assert entry.command_kind == "stop" or calls[-2] == "stop"
        return ConversationControlResult(entry.command_kind, True, "完成", control_state="completed")

    reconciler = _reconciler(
        tmp_path, submit=submit, status=lambda _: None, callbacks=events,
    )
    for _ in range(12):
        calls.clear()
        events.clear()
        stop_id, new_id = sorted((f"{ids.getrandbits(128):032x}" for _ in range(2)), reverse=True)
        stop = TuiControlOperationEntry(stop_id, "/stop", "stop")
        new = TuiControlOperationEntry(new_id, "/new", "new")
        known = TuiControlOperationEntry("known", "/compact", "compact", operation_id="gwctl-known")
        for entry in (stop, new, known):
            reconciler.enqueue(entry)

        def read_lane():
            return _lane_entries(reconciler._read_entries(), False)
        first, poll = read_lane()
        assert first.message_id == stop_id
        assert poll.operation_id == "gwctl-known"
        assert read_lane() == [first, poll]

        reconciler._reconcile_one(first)
        backed_off, poll = read_lane()
        assert backed_off.message_id == stop_id
        assert backed_off.next_attempt_at > first.next_attempt_at
        assert poll.operation_id == "gwctl-known"
        reconciler._reconcile_one(backed_off)
        latest, poll = read_lane()
        assert latest.message_id == stop_id
        assert latest.attempts == 2

        reconciler._reconcile_one(latest)
        next_write, poll = read_lane()
        assert next_write.message_id == new_id
        reconciler._reconcile_one(next_write)
        reconciler._finish(poll, lambda: None)
        assert reconciler._read_entries() == {}
        assert calls == ["stop", "stop", "stop", "new"]
        assert events == [
            ("error", "RuntimeError"), ("complete", stop_id, ""), ("complete", new_id, "")
        ]


def test_control_outbox_path_does_not_embed_session_text(tmp_path) -> None:
    path = tui_control_operation_outbox_path(tmp_path, "../../another/session")

    assert path.parent == tmp_path / "client_outbox"
    assert path.name.startswith("tui-control-")
    assert "session" not in path.name


def _request_target(turn_id="gwreq-turn-1", *, kind="request"):
    from agent_py_agent.agent.gateway_parts.execution_target import GatewayExecutionTarget

    return GatewayExecutionTarget("thread-1", kind, turn_id, "claim-1").to_dict()


def _post_turn_params(runtime, entries):
    return SimpleNamespace(
        use_gateway=True, tui_runtime=runtime, state_lock=threading.RLock(),
        is_running_ref=[True], running_request_id_ref=["gwreq-turn-1"],
        local_run_ref=[None], running_prompt_ref=["上一轮"], running_started_at_ref=[1.0],
        runtime_inject=[], prompt_files=[], args=SimpleNamespace(no_save=False, resume_context=None),
        current_session_id=runtime.session_id, jobs=Queue(), pending_jobs_ref_for_enqueue=[0],
        agent=SimpleNamespace(request_active_turn_input=lambda *_args, **_kwargs: pytest.fail("不应直接调用运输")),
        active_input_reconciler=SimpleNamespace(enqueue=entries.append),
    )


@pytest.mark.parametrize("late_poll", [False, True])
@pytest.mark.parametrize("reset_refs", [False, True])
@pytest.mark.parametrize("summary", [
    TuiTurnSummary(response_text="上一轮完成"),
    TuiTurnSummary(ok=False, error="执行失败"),
    TuiTurnSummary(ok=False, interrupted=True),
])
def test_post_turn_prompt_is_fresh_without_waiting_for_notice_poll(summary, late_poll, reset_refs):
    from agent_py_agent.cli.chat_parts import tui_actions
    from agent_py_agent.cli.chat_parts.tui_worker import _reset_worker_refs

    runtime, entries = TuiRuntime("post-turn-prompt"), []
    params = _post_turn_params(runtime, entries)
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.begin_turn("chat-turn-1", task_progress_generation_id="gwreq-turn-1")
    polled_target = _request_target()
    runtime.publish_execution_target(polled_target)

    runtime.complete_turn("chat-turn-1", summary)
    if reset_refs:
        _reset_worker_refs(params)
    if late_poll:
        # 载荷在完成前已取得，完成后才发表；不推进时钟，也不等待下一次轮询。
        runtime.publish_execution_target(polled_target)
    text = "看下现在几点了"
    assert tui_actions._tui_submit_active_turn_input(params, text, display_text=text) is False
    assert entries == [] and runtime.store.snapshot().pending_steers == ()
    assert runtime.execution_target() is None
    tui_actions._tui_enqueue_job(params, text)
    job = params.jobs.get_nowait()
    assert job.user == text and job.request_id not in {"chat-turn-1", "gwreq-turn-1"}
    assert params.pending_jobs_ref_for_enqueue == [1]


def test_released_foreground_target_cannot_be_republished_without_response():
    runtime = TuiRuntime("released-target")
    target = _request_target()
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.publish_execution_target(target)

    runtime.release_gateway_request("gwreq-turn-1")

    assert runtime.execution_target() is None
    assert runtime.publish_execution_target(target) is False
    assert runtime.execution_target() is None


@pytest.mark.parametrize("turn_id", ["chat-turn-1", "gwreq-turn-1"])
def test_complete_turn_retires_local_and_gateway_ids_without_ownership(turn_id):
    runtime = TuiRuntime("complete-without-ownership")
    runtime.begin_turn("chat-turn-1", task_progress_generation_id="gwreq-turn-1")
    target = _request_target(turn_id)
    runtime.publish_execution_target(target)

    runtime.complete_turn("chat-turn-1", TuiTurnSummary(ok=False, interrupted=True))

    assert runtime.execution_target() is None
    assert runtime.publish_execution_target(target) is False


@pytest.mark.parametrize("successor", [None, "request", "task"])
def test_enter_rechecks_completed_id_after_execution_snapshot_read(monkeypatch, successor):
    from agent_py_agent.cli.chat_parts import tui_actions
    from agent_py_agent.cli.chat_parts.tui_worker import _reset_worker_refs

    runtime, entries = TuiRuntime("enter-completion-race"), []
    params = _post_turn_params(runtime, entries)
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.begin_turn("chat-turn-1", task_progress_generation_id="gwreq-turn-1")
    runtime.publish_execution_target(_request_target())
    read_target = runtime.execution_target
    replacement = _request_target("server-still-running", kind=successor) if successor else None

    def read_then_complete():
        captured = read_target()
        runtime.complete_turn("chat-turn-1", TuiTurnSummary(response_text="完成"))
        _reset_worker_refs(params)
        if replacement:
            runtime.publish_execution_target(replacement)
        return captured

    monkeypatch.setattr(runtime, "execution_target", read_then_complete)
    assert tui_actions._tui_submit_active_turn_input(params, "新消息", display_text="新消息") is False
    assert entries == [] and runtime.store.snapshot().pending_steers == ()
    assert read_target() == replacement, "清旧目标不能误清并发发表的新目标"


@pytest.mark.parametrize("kind", ["request", "task"])
def test_late_finished_request_does_not_replace_another_execution_target(kind):
    runtime = TuiRuntime("late-target-preserves-current")
    stale = _request_target()
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.release_gateway_request("gwreq-turn-1")
    current = _request_target("remote-request" if kind == "request" else "gwreq-turn-1", kind=kind)
    runtime.publish_execution_target(current)

    assert runtime.publish_execution_target(stale) is False
    assert runtime.execution_target() == current


@pytest.mark.parametrize("kind", ["request", "task"])
def test_idle_local_worker_keeps_unfinished_server_target_steerable(kind):
    from agent_py_agent.cli.chat_parts import tui_actions

    runtime, entries = TuiRuntime("idle-server-target"), []
    params = _post_turn_params(runtime, entries)
    params.is_running_ref[0], params.running_request_id_ref[0] = False, ""
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.release_gateway_request("gwreq-turn-1")
    current = _request_target("remote-request" if kind == "request" else "gwreq-turn-1", kind=kind)
    runtime.publish_execution_target(current)

    assert tui_actions._tui_submit_active_turn_input(params, "补充消息", display_text="补充消息") is True
    assert len(entries) == 1 and entries[0].expected_execution == current
    assert entries[0].expected_turn_id == current["turn_id"]
    assert [entry.text for entry in runtime.store.snapshot().pending_steers] == ["补充消息"]
    assert params.jobs.empty()


def test_completed_foreground_identity_window_is_bounded():
    from agent_py_agent.cli.chat_parts.tui_identity_window import TuiIdentityWindow

    runtime = TuiRuntime("bounded-completed-targets")
    assert isinstance(getattr(runtime, "_completed_gateway_requests", None), TuiIdentityWindow)
    runtime._completed_gateway_requests = TuiIdentityWindow(maximum=2)
    for turn_id in ("gwreq-one", "gwreq-two", "gwreq-three"):
        runtime.register_gateway_request(turn_id)
        runtime.release_gateway_request(turn_id)
    assert tuple(runtime._completed_gateway_requests) == ("gwreq-two", "gwreq-three")
    assert runtime.publish_execution_target(_request_target("gwreq-three")) is False


def test_notice_refresh_wakes_when_active_work_ends_without_phase_change():
    from agent_py_agent.cli.chat_parts.tui_threading import _NoticeRefreshWake

    runtime = TuiRuntime("completion-notice-wake")
    runtime.update_background_activity(1)
    before = runtime.store.snapshot()
    assert before.has_active_work
    wake = _NoticeRefreshWake(runtime, None)
    try:
        runtime.update_background_activity(0)
        after = runtime.store.snapshot()
        assert not after.has_active_work and after.status.phase == before.status.phase
        assert wake.event.is_set(), "活动结束必须打断通知等待，而非继续睡满空闲间隔"
    finally:
        wake.close()


def test_unknown_foreground_observation_does_not_retire_live_server_request():
    from agent_py_agent.cli.chat_parts import tui_actions
    from agent_py_agent.cli.chat_parts.tui_worker import _reset_worker_refs

    runtime, entries = TuiRuntime("unknown-foreground-observation"), []
    params = _post_turn_params(runtime, entries)
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.begin_turn("chat-turn-1", task_progress_generation_id="gwreq-turn-1")
    target = _request_target()
    runtime.publish_execution_target(target)
    runtime.complete_turn("chat-turn-1", TuiTurnSummary(ok=False, outcome_unknown=True))
    _reset_worker_refs(params)

    runtime.publish_execution_target(target)
    assert tui_actions._tui_submit_active_turn_input(params, "继续核对", display_text="继续核对") is True
    assert len(entries) == 1 and entries[0].expected_execution == target
    assert runtime.execution_target() == target


def test_gateway_attachment_rollback_does_not_retire_live_server_request():
    from agent_py_agent.cli.chat_parts import tui_actions

    runtime, entries = TuiRuntime("attachment-rollback"), []
    params = _post_turn_params(runtime, entries)
    params.is_running_ref[0], params.running_request_id_ref[0] = False, ""
    target = _request_target()
    runtime.publish_execution_target(target)

    def reject_queue(_job):
        raise RuntimeError("local observer queue unavailable")

    params.jobs = SimpleNamespace(put=reject_queue)
    with pytest.raises(RuntimeError, match="local observer queue unavailable"):
        tui_actions._tui_attach_gateway_job(params, "已入队消息", display_text="已入队消息",
            gateway_request_id="gwreq-turn-1", client_message_id="input-1")
    assert params.pending_jobs_ref_for_enqueue == [0]
    runtime.publish_execution_target(target)
    assert tui_actions._tui_submit_active_turn_input(params, "继续核对", display_text="继续核对") is True
    assert len(entries) == 1 and entries[0].expected_execution == target
    params.jobs = Queue()
    tui_actions._tui_attach_gateway_job(params, "已入队消息", display_text="已入队消息",
        gateway_request_id="gwreq-turn-1", client_message_id="input-1")
    assert params.jobs.get_nowait().gateway_request_id == "gwreq-turn-1"


def test_steer_stop_new_then_next_prompt_has_no_stale_foreground_target():
    from agent_py_agent.cli.chat_parts import tui_actions
    from agent_py_agent.cli.chat_parts.tui_worker import _reset_worker_refs

    runtime, steers, controls = TuiRuntime("steer-stop-new-sequence"), [], []
    params = _post_turn_params(runtime, steers)
    params.control_operation_reconciler = SimpleNamespace(enqueue_background=lambda entry, _callback: controls.append(entry))
    runtime.register_gateway_request("gwreq-turn-1")
    runtime.begin_turn("chat-turn-1", task_progress_generation_id="gwreq-turn-1")
    runtime.publish_execution_target(_request_target())
    assert tui_actions._tui_submit_active_turn_input(params, "补充证据", display_text="补充证据") is True
    assert len(steers) == 1 and steers[0].expected_turn_id == "gwreq-turn-1"
    assert tui_actions._tui_submit_control_operation(params, "/stop") is True
    assert len(controls) == 1 and controls[0].expected_turn_id == "gwreq-turn-1"
    assert controls[0].command_kind == "stop" and runtime.request_interrupt()
    runtime.complete_turn("chat-turn-1", TuiTurnSummary(ok=False, interrupted=True))
    _reset_worker_refs(params)
    # 模拟宿主已确认/new后的原显示入口，不以本地显示动作证明服务端真的执行了/new。
    runtime.publish_conversation_reset("thread-next")
    assert runtime.publish_execution_target(_request_target()) is False
    assert tui_actions._tui_submit_active_turn_input(params, "下一轮对话", display_text="下一轮对话") is False
    tui_actions._tui_enqueue_job(params, "下一轮对话")
    assert params.jobs.get_nowait().user == "下一轮对话"
    snapshot = runtime.store.snapshot()
    assert snapshot.pending_steers == () and not snapshot.has_active_work
    assert runtime.execution_target() is None
    assert not runtime._turns and not runtime._completing_turns
    assert not runtime._foreground_gateway_bindings and not runtime._owned_gateway_requests


def test_two_reconcilers_observing_the_same_stop_receipt_reply_once(tmp_path):
    replies = []
    final = ConversationControlResult(
        "stop", True, "已停止原回合。", operation_id="original", control_state="completed",
        delivery_status="accepted",
    )
    first = _reconciler(tmp_path, submit=None, status=lambda _: final, callbacks=replies)
    entry = TuiControlOperationEntry("stop-shared", "/stop", "stop", operation_id="original")
    first.enqueue(entry)
    second = _reconciler(tmp_path, submit=None, status=lambda _: final, callbacks=replies)
    other = second._read_entries()[entry.message_id]

    def finish_other(_):
        second._reconcile_one(other)
        return final

    first.status = finish_other
    first._reconcile_one(entry)
    assert not second._read_entries()
    assert [event for event in replies if event[0] == "complete"] == [("complete", "stop-shared", "original")]


def test_legacy_stop_without_age_does_not_receive_a_fresh_window(tmp_path):
    callbacks = []
    old = TuiControlOperationEntry("old", "/stop", "stop").to_dict()
    old.pop("stop_expires_at", None)
    old["next_attempt_at"] = time.time() + 1000
    (tmp_path / "control-outbox.json").write_text(json.dumps({
        "schema_version": "tui_control_operation_outbox.v1", "entries": {"old": old},
    }))
    worker = _reconciler(tmp_path, submit=lambda _: pytest.fail("expired POST"), status=None, callbacks=callbacks)
    entry = worker._read_entries()["old"]
    assert entry.next_attempt_at <= time.time()
    worker._reconcile_one(entry)
    assert not worker._read_entries()
    assert callbacks == [("restore", "old"), ("unknown", "old", "")]


def test_expiring_stop_cannot_remove_another_terminals_get_only_row(tmp_path, monkeypatch):
    events = []
    stop = TuiControlOperationEntry("original", "/stop", "stop")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)

    def submit(entry):
        nonlocal now
        assert other._replace(replace(entry, operation_id="bound"))
        now = stop.stop_expires_at
        return ConversationControlResult("stop", False, "", control_state="transport_unknown")

    first = _reconciler(tmp_path, submit=submit, status=None, callbacks=events)
    first.enqueue(stop)
    other = _reconciler(tmp_path, submit=None, status=None)
    first._reconcile_one(stop)
    assert not events and other._read_entries()["original"].operation_id == "bound"


def test_stop_worker_bypasses_an_inflight_new_including_retry(tmp_path):
    calls = []
    release = []
    started = []

    def submit(entry):
        calls.append(entry.message_id)
        if entry.command_kind == "new":
            started.append(True)
            until = time.monotonic() + 3
            while not release and time.monotonic() < until:
                time.sleep(0.005)
        elif entry.attempts == 0:
            return ConversationControlResult("stop", False, "暂不可用", control_state="transport_unknown")
        return ConversationControlResult(entry.command_kind, True, "完成", control_state="completed")

    reconciler = _reconciler(tmp_path, submit=submit, status=pytest.fail)
    reconciler.stop_event.clear()
    try:
        reconciler.enqueue(TuiControlOperationEntry("slow", "/new", "new"))
        until = time.monotonic() + 2
        while not started and time.monotonic() < until:
            time.sleep(0.005)
        assert started
        deadline = time.monotonic() + 1
        reconciler.enqueue(TuiControlOperationEntry("stop", "/stop", "stop", expected_turn_id="turn"))
        while len(calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert calls == ["slow", "stop", "stop"] and time.monotonic() < deadline
    finally:
        release.append(True)
        reconciler.stop_event.set()
        for worker in (reconciler._worker, reconciler._settings_worker, getattr(reconciler, "_stop_worker", None)):
            if worker is not None:
                worker.join(timeout=2)


@pytest.mark.parametrize("kind,command", [("model", "/model B"), ("effort", "/effort high")])
def test_retried_text_setting_and_new_keep_session_order(tmp_path, kind, command):
    session, saves = ["original"], []

    def submit(entry):
        if entry.command_kind == "new":
            session.append("successor")
        elif not entry.attempts:
            return ConversationControlResult(kind, False, "忙", delivery_status="rejected",
                                             error_code="GATEWAY_LOCK_BUSY", control_state="transport_unknown",
                                             details={"effect_outcome": "not_started", "retryable": True})
        else:
            saves.append(session[-1])
        return ConversationControlResult(entry.command_kind, True, "完成", control_state="completed")

    worker = _reconciler(tmp_path, submit=submit, status=pytest.fail)
    worker.enqueue(TuiControlOperationEntry("before", command, kind))
    worker._reconcile_one(worker._read_entries()["before"])
    worker.enqueue(TuiControlOperationEntry("switch", "/new", "new"))
    worker.enqueue(TuiControlOperationEntry("after", command, kind))
    worker.enqueue(TuiControlOperationEntry("stop", "/stop", "stop", expected_turn_id="original"))
    assert [row.message_id for row in _lane_entries(worker._read_entries(), False)] == ["stop"]
    worker._finish(worker._read_entries()["stop"], lambda: None)
    worker._reconcile_one(_lane_entries(worker._read_entries(), True)[0])
    assert not _lane_entries(worker._read_entries(), True)
    worker._reconcile_one(_lane_entries(worker._read_entries(), False)[0])
    for _ in range(2):
        worker._reconcile_one(_lane_entries(worker._read_entries(), True)[0])
    assert saves == ["original", "successor"] and not worker._read_entries()


@pytest.mark.parametrize("bound", [False, True])
def test_setting_retry_window_survives_restart_and_releases_new(tmp_path, monkeypatch, bound):
    from agent_py_agent.cli.chat_parts.control_runtime import CONTROL_RETRY_WINDOW_SECONDS

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    calls, events = [], []

    def submit(entry):
        calls.append(entry.message_id)
        return ConversationControlResult("effort", False, "忙", delivery_status="rejected",
                                         operation_id="op" if bound else "", error_code="GATEWAY_LOCK_BUSY",
                                         control_state="executing" if bound else "transport_unknown",
                                         details={"effect_outcome": "not_started", "retryable": True})

    worker = _reconciler(tmp_path, submit=submit, status=pytest.fail)
    worker.enqueue(TuiControlOperationEntry("setting", "/effort high", "effort"))
    worker.enqueue(TuiControlOperationEntry("switch", "/new", "new"))
    worker._reconcile_one(worker._read_entries()["setting"])
    assert not _lane_entries(worker._read_entries(), False)
    now += CONTROL_RETRY_WINDOW_SECONDS
    restored = _reconciler(tmp_path, submit=submit, status=pytest.fail, callbacks=events)
    events.clear()
    restored._reconcile_one(restored._read_entries()["setting"])
    assert calls == ["setting"]
    assert events == [("unknown", "setting", "op" if bound else "")]
    assert [row.message_id for row in _lane_entries(restored._read_entries(), False)] == ["switch"]
