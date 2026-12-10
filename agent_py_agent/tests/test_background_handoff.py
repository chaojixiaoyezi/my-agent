"""v2 后台启动与清理开发合同；隔离 OS 进程或明确替身，不替代真实 TUI 验收。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

# 仅真实创建/接管 launcher 的用例声明依赖；合成状态机用例不应被环境跳过。
_requires_background_launcher_identity = pytest.mark.sandbox_capability(
    "background_launcher_identity"
)

from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.tooling import background_process_launch as launch
from agent_py_agent.agent.tooling import process_registry as registry_module
from agent_py_agent.agent.tooling import process_session_cleanup as cleanup_module
from agent_py_agent.agent.tooling.process_registry import (
    ProcessRegistry,
    ProcessSessionAuthorityError,
    ProcessTerminationReceipt,
)
from agent_py_agent.agent.tooling.process_session_cleanup import (
    ProcessSessionCleanupError,
    stop_process_session,
)
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    ProcessSessionTransaction,
)
from agent_py_agent.agent.tooling.shell import _background_launch_failure, _background_start_outcome
from agent_py_agent.tests._managed_process_harness import delay_first_host_startup, managed_request


# LLM: 仅替换观察层的 Store/进程探测，精确安排读状态后 host 提交终态；禁止真实启动或用 sleep 等待交错。
# 函数用途: 为启动竞态测试提供旧快照和随后提交的记录，同时记录是否只读取原会话。
@pytest.fixture
def startup_exit_window(monkeypatch):
    def arrange(initial, terminal, *, token=None):
        state = {"record": {"status": initial, "stop_requested": False}, "load_error": None}
        events = []

        def load(session_id):
            events.append(("load", session_id))
            return SimpleNamespace(record=dict(state["record"]), load_error=state["load_error"])

        def transaction_load(session_id):
            report = load(session_id)
            if report.load_error:
                raise OSError("fixture authority read error")
            return report.record

        @contextmanager
        def transaction(*, wait_check):
            wait_check()
            yield SimpleNamespace(load=transaction_load)

        def terminated(pid, birth):
            events.append(("terminated", pid, birth))
            state.update(terminal)
            if token is not None:
                token.cancel("cancel at observed host exit")
            return True

        monkeypatch.setattr(launch, "_process_instance_terminated", terminated)
        monkeypatch.setattr(launch.time, "sleep", lambda _: pytest.fail("退出后应立即复读，不得加等待"))
        return SimpleNamespace(load=load, transaction=transaction), events

    return arrange


@pytest.mark.parametrize("initial", ["starting", "running"])
@pytest.mark.parametrize("exit_code", [0, 23])
def test_startup_rereads_committed_exit_after_host_termination(startup_exit_window, initial, exit_code):
    terminal = {"status": "exited", "stop_requested": False, "exit_code": exit_code}
    store, events = startup_exit_window(initial, {"record": terminal})
    launch._observe_startup(store, "bg-original", 42, "host-birth", 3)
    assert events == [("load", "bg-original"), ("terminated", 42, "host-birth"), ("load", "bg-original")]
    assert store.load("bg-original").record == terminal


@pytest.mark.parametrize("second", ["starting", "running", "unknown", "not_started", "killed", "stopped", "missing", "corrupt"])
def test_startup_exit_reread_does_not_accept_unresolved_or_revoked_state(startup_exit_window, second):
    record = {"status": "exited" if second == "stopped" else second, "stop_requested": second == "stopped"}
    if second == "missing":
        record = {}
    store, events = startup_exit_window("running", {
        "record": record, "load_error": {"test": True} if second == "corrupt" else None,
    })
    with pytest.raises((OSError, RuntimeError)):
        launch._observe_startup(store, "bg-original", 42, "host-birth", 3)
    assert events == [("load", "bg-original"), ("terminated", 42, "host-birth"), ("load", "bg-original")]


def test_cancel_at_host_exit_prevents_startup_handoff(startup_exit_window):
    token = CancellationToken()
    store, events = startup_exit_window("running", {
        "record": {"status": "exited", "stop_requested": False, "exit_code": 0},
    }, token=token)
    with bind_cancellation_token(token), pytest.raises(ToolCancelled):
        launch._observe_startup(store, "bg-original", 42, "host-birth", 3)
    assert events == [("load", "bg-original"), ("terminated", 42, "host-birth")]


@_requires_background_launcher_identity
def test_startup_authority_lock_deadline_keeps_original_handoff_unconfirmed(tmp_path, monkeypatch):
    request = managed_request(tmp_path)
    observed = launch._observe_startup
    # 锁持有者是独立进程，避开进程内互斥替代 OS 锁的情况。
    code = '''import sys
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
print("ready", flush=True)
if sys.stdin.readline().strip() == "lock":
    with ProcessSessionStore(sys.argv[1]).transaction():
        print("held", flush=True)
        sys.stdin.readline()
'''
    observed_hosts = []
    observation_start = []
    with subprocess.Popen([sys.executable, "-c", code, str(request.store_root)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
        try:
            assert holder.stdout.readline().strip() == "ready"

            def hold_during_observation(store, session_id, pid, birth, timeout):
                observed_hosts.append((session_id, pid, birth))
                holder.stdin.write("lock\n")
                holder.stdin.flush()
                assert holder.stdout.readline().strip() == "held"
                observation_start.append(time.monotonic())
                return observed(store, session_id, pid, birth, timeout)

            monkeypatch.setattr(launch, "_observe_startup", hold_during_observation)
            with pytest.raises(launch.BackgroundLaunchError) as caught:
                launch.start_background_process(request, startup_timeout_seconds=0.1)
            assert time.monotonic() - observation_start[0] < 3
            assert holder.poll() is None
        finally:
            holder.stdin.close()
            holder.wait(timeout=5)
    error = caught.value
    assert isinstance(error.cause, TimeoutError) and not error.cleanup_confirmed
    assert len(observed_hosts) == 1
    session_id, pid, birth = observed_hosts[0]
    assert (session_id, pid) == (error.record["session_id"], error.process.pid) and birth
    assert error.cleanup_error["session_ids"] == [session_id]
    assert error.cleanup_error["termination_receipts"][0]["confirmed"]
    saved = ProcessSessionStore(request.store_root).load(error.record["session_id"]).record
    assert saved and not saved["handoff_confirmed"]
    assert _background_launch_failure("run_command", error).effect_outcome == "unknown"


@pytest.mark.parametrize("checkpoint", [1, 2, 3])
@_requires_background_launcher_identity
def test_revoked_original_authority_blocks_reservation_spawn_or_handoff(tmp_path, checkpoint):
    calls = []

    def authority():
        calls.append(1)
        if len(calls) == checkpoint:
            raise RuntimeError("original attempt closed")

    request = managed_request(tmp_path, authority_check=authority)
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(request)
    error = caught.value
    assert error.cleanup_confirmed
    assert error.record["child_launch_started"] is (checkpoint == 3)
    assert not error.record["handoff_confirmed"]
    assert error.record["status"] == (
        "killed" if checkpoint == 3 else "not_started" if checkpoint == 2 else "starting"
    )
    result = _background_launch_failure("run_command", error)
    assert result.effect_outcome == ("failed" if checkpoint == 3 else "not_started")


@_requires_background_launcher_identity
def test_cancel_during_last_authority_read_cleans_pre_handoff_child(tmp_path):
    token = CancellationToken()
    calls = []

    def authority():
        calls.append(1)
        if len(calls) == 3:
            token.cancel("interrupt while authority read returns")

    with bind_cancellation_token(token), pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(managed_request(tmp_path, authority_check=authority))
    error = caught.value
    assert isinstance(error.cause, ToolCancelled)
    assert error.cleanup_confirmed and error.record["stop_requested"]
    assert not error.record["handoff_confirmed"]
    assert registry_module._process_instance_terminated(
        error.record["child_pid"], error.record["child_pid_birth_token"]
    )
    assert _background_launch_failure("run_command", error).error_code == "CANCELLED"


@_requires_background_launcher_identity
def test_stop_freezes_startup_before_handoff(tmp_path, monkeypatch):
    request = managed_request(tmp_path)
    observed = launch._observe_startup
    frozen = []

    def stop_after_observation(store, session_id, pid, birth, timeout):
        observed(store, session_id, pid, birth, timeout)
        frozen.extend(store.request_stop(request.execution_scope).records)

    monkeypatch.setattr(launch, "_observe_startup", stop_after_observation)
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(request)
    assert [row["session_id"] for row in frozen] == [caught.value.record["session_id"]]
    assert caught.value.cleanup_confirmed
    assert caught.value.record["status"] == "killed"
    assert not caught.value.record["handoff_confirmed"]


@_requires_background_launcher_identity
def test_launcher_crash_before_handoff_is_recovered_by_host(tmp_path):
    script = "\n".join(
        [
            "import os",
            "from pathlib import Path",
            "from agent_py_agent.agent.tooling import background_process_launch as launch",
            "from agent_py_agent.tests._managed_process_harness import managed_request",
            "calls = []",
            "def authority():",
            "    calls.append(1)",
            "    if len(calls) == 3: os._exit(27)",
            f"launch.start_background_process(managed_request(Path({str(tmp_path)!r}), authority_check=authority))",
        ]
    )
    launcher = subprocess.run(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], timeout=8
    )
    assert launcher.returncode == 27
    store = ProcessSessionStore(tmp_path / "authority")
    records, errors = store.list_records()
    assert not errors and len(records) == 1
    selected = records[0]
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = store.load(selected["session_id"]).record
            if current["status"] == "killed":
                break
            time.sleep(0.05)
        assert current["status"] == "killed"
        assert current["reason"] == "launcher_unavailable"
        assert not current["handoff_confirmed"]
        assert current["termination"]["confirmed"]
    finally:
        stop_process_session(store, store.load(selected["session_id"]).record)


@_requires_background_launcher_identity
def test_explicit_attached_lifetime_stops_after_launcher_crash_even_after_handoff(tmp_path):
    script = "\n".join([
        "import os", "from pathlib import Path",
        "from agent_py_agent.agent.tooling.background_process_launch import start_background_process",
        "from agent_py_agent.tests._managed_process_harness import managed_request",
        f"start_background_process(managed_request(Path({str(tmp_path)!r}), stop_on_launcher_exit=True))",
        "os._exit(28)",
    ])
    launcher = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], timeout=8)
    assert launcher.returncode == 28
    store = ProcessSessionStore(tmp_path / "authority")
    records, errors = store.list_records()
    assert not errors and len(records) == 1
    selected = records[0]
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = store.load(selected["session_id"]).record
            if current["status"] == "killed":
                break
            time.sleep(0.05)
        assert current["handoff_confirmed"]
        assert current["status"] == "killed" and current["reason"] == "launcher_unavailable"
        assert current["termination"]["confirmed"]
    finally:
        stop_process_session(store, store.load(selected["session_id"]).record)


@_requires_background_launcher_identity
def test_host_enforces_original_deadline_after_handoff_without_parent_polling(tmp_path):
    request = managed_request(tmp_path, deadline_monotonic=time.monotonic() + 3)
    hosted = launch.start_background_process(request)
    store = ProcessSessionStore(request.store_root)
    try:
        hosted.process.wait(timeout=6)
        record = store.load(hosted.record["session_id"]).record
        assert record["status"] == "killed" and record["reason"] == "deadline_exceeded"
        assert record["handoff_confirmed"] and record["termination"]["confirmed"]
    finally:
        stop_process_session(store, store.load(hosted.record["session_id"]).record, host_process=hosted.process)


@pytest.mark.parametrize("value", [-1, True, float("nan"), float("inf")])
def test_launch_lifetime_rejects_invalid_values_before_store_writes(tmp_path, value):
    with pytest.raises(ValueError):
        managed_request(tmp_path, deadline_monotonic=value)
    assert not (tmp_path / "authority").exists()


@_requires_background_launcher_identity
def test_expired_deadline_cannot_start_child(tmp_path):
    with pytest.raises(launch.BackgroundLaunchError) as error:
        launch.start_background_process(managed_request(tmp_path, deadline_monotonic=time.monotonic() - 1))
    assert error.value.cleanup_confirmed
    assert not error.value.record["child_launch_started"]


@_requires_background_launcher_identity
def test_host_loss_does_not_fake_child_exit_and_exact_stop_recovers(tmp_path):
    hosted = launch.start_background_process(managed_request(tmp_path))
    registry = ProcessRegistry()
    record = registry.attach(hosted.record, hosted.process, hosted.store_root)
    try:
        os.kill(hosted.process.pid, signal.SIGKILL)
        hosted.process.wait(timeout=4)
        assert not registry_module._process_instance_terminated(
            record.child_pid, record.persisted_snapshot["child_pid_birth_token"]
        )
        status = registry.status(record.session_id, store_root=hosted.store_root)
        assert status["status"] == "unknown"
        assert registry.wait(record.session_id, 0.02, store_root=hosted.store_root)[
            "wait_timed_out"
        ]
    finally:
        stopped = registry.kill(record.session_id, store_root=hosted.store_root)
        assert stopped["termination"]["confirmed"]
        assert stopped["status"] == "killed"


@_requires_background_launcher_identity
def test_one_session_stop_does_not_stop_another_session_of_same_task(tmp_path):
    first_request = managed_request(tmp_path / "a")
    second_request = replace(first_request, log_path=tmp_path / "b.log")
    first = launch.start_background_process(first_request)
    second = launch.start_background_process(second_request)
    registry = ProcessRegistry()
    a = registry.attach(first.record, first.process, first.store_root)
    b = registry.attach(second.record, second.process, second.store_root)
    try:
        assert registry.kill(a.session_id)["termination"]["confirmed"]
        assert registry.status(b.session_id)["status"] == "running"
        assert not registry.get(b.session_id).persisted_snapshot["stop_requested"]
    finally:
        registry.kill(a.session_id)
        registry.kill(b.session_id)


@_requires_background_launcher_identity
def test_healthy_terminal_read_reaps_local_host_without_replacing_child_code(tmp_path):
    hosted = launch.start_background_process(
        managed_request(tmp_path, "import time; time.sleep(1); raise SystemExit(7)")
    )
    registry = ProcessRegistry()
    record = registry.attach(hosted.record, hosted.process, hosted.store_root)
    result = registry.wait(record.session_id, 5)
    assert result["status"] == "exited" and result["exit_code"] == 7
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and hosted.process.returncode is None:
        registry.status(record.session_id)
        time.sleep(0.02)
    assert hosted.process.returncode is not None


@_requires_background_launcher_identity
def test_hot_cache_reads_current_revision_and_bad_redo_cannot_restore_stale_success(tmp_path):
    request = managed_request(tmp_path)
    store = ProcessSessionStore(request.store_root)
    row = store.write(launch._reservation(request, "bg-shared"))
    registry = ProcessRegistry()
    record = registry.get(row["session_id"], store_root=store.root)
    assert record.status == "starting"
    changed = store.write({**row, "stop_requested": True})
    assert registry.get(row["session_id"], store_root=store.root).to_record() == changed
    (store.root / ".process-sessions.redo.json").write_text("bad redo")
    with pytest.raises(ProcessSessionAuthorityError):
        registry.status(row["session_id"], store_root=store.root)
    rows, errors = registry.list_report(store_root=store.root)
    assert rows == [] and errors


@_requires_background_launcher_identity
def test_same_session_id_in_two_stores_remains_separate(tmp_path):
    registry = ProcessRegistry()
    for name in ("a", "b"):
        request = managed_request(tmp_path / name)
        store = ProcessSessionStore(request.store_root)
        payload = store.write(launch._reservation(request, "bg-same"))
        assert registry.get("bg-same", store_root=store.root).to_record() == payload
    assert registry.get("bg-same") is None
    assert registry.get(
        "bg-same", store_root=tmp_path / "a" / "authority"
    ).access_scope.owner_home == str(tmp_path / "a")
    assert registry.get(
        "bg-same", store_root=tmp_path / "b" / "authority"
    ).access_scope.owner_home == str(tmp_path / "b")


@pytest.mark.parametrize("birth", ["old-birth", ""])
def test_frozen_birth_is_checked_inside_termination_before_any_signal(monkeypatch, birth):
    monkeypatch.setattr(
        registry_module, "_process_tree_snapshot", lambda pid: ({pid: "new-birth"}, True)
    )
    monkeypatch.setattr(
        registry_module,
        "_signal_process_snapshot",
        lambda *_args: pytest.fail("must not signal reused PID"),
    )
    result = registry_module.terminate_process_tree(8123, None, expected_birth_token=birth)
    assert not result.confirmed
    assert result.unresolved_pids == (8123,)


def _bound_record(tmp_path, status="running"):
    request = managed_request(tmp_path)
    record = launch._reservation(request, "bg-bound")
    record.update(
        pid=8123,
        pid_birth_token="host-birth",
        child_pid=8124,
        child_pid_birth_token="child-birth",
        child_launch_started=True,
        started_at=time.time(),
        status=status,
        finished_at=time.time() if status == "exited" else None,
    )
    store = ProcessSessionStore(request.store_root)
    return store, store.write(record)


@_requires_background_launcher_identity
def test_unresolved_descendant_cannot_be_hidden_by_terminal_parent_status(tmp_path, monkeypatch):
    store, record = _bound_record(tmp_path, "exited")
    receipt = ProcessTerminationReceipt("SIGTERM->SIGKILL", False, 0, 3, (8125,))
    monkeypatch.setattr(cleanup_module, "_terminate_frozen_instances", lambda *_args: (receipt,))
    monkeypatch.setattr(cleanup_module, "_process_instance_terminated", lambda *_args: True)
    result = stop_process_session(store, record)
    assert not result.confirmed and result.terminations[0].unresolved_pids == (8125,)


@_requires_background_launcher_identity
def test_cleanup_after_signals_preserves_receipts_when_final_save_fails(tmp_path, monkeypatch):
    store, record = _bound_record(tmp_path)
    receipt = ProcessTerminationReceipt("SIGTERM", True, -15, 2)
    monkeypatch.setattr(cleanup_module, "_terminate_frozen_instances", lambda *_args: (receipt,))
    monkeypatch.setattr(cleanup_module, "_process_instance_terminated", lambda *_args: True)
    original = ProcessSessionTransaction.write

    def fail_final(self, payload):
        if payload["status"] == "killed":
            raise OSError("final write unavailable")
        return original(self, payload)

    monkeypatch.setattr(ProcessSessionTransaction, "write", fail_final)
    with pytest.raises(ProcessSessionCleanupError) as caught:
        stop_process_session(store, record)
    assert caught.value.report["committed"] is True
    assert caught.value.report["termination_receipts"][0]["confirmed"] is True
    assert store.load(record["session_id"]).record["stop_requested"]
    assert store.load(record["session_id"]).record["status"] == "running"


@_requires_background_launcher_identity
def test_uncertain_cleanup_cannot_use_old_reservation_as_not_started(tmp_path):
    record = launch._reservation(managed_request(tmp_path), "bg-unreadable")
    error = launch.BackgroundLaunchError(OSError("authority unavailable"), record, False)
    outcome = _background_launch_failure("run_command", error)
    assert not outcome.ok and outcome.effect_outcome == "unknown"
    assert json.loads(outcome.output)["status"] == "unknown"


@pytest.mark.parametrize(
    "status,code,ok",
    [("killed", 0, False), ("exited", 0, True), ("exited", None, False), ("unknown", None, False)],
)
def test_initial_result_does_not_promote_killed_or_unknown_to_success(
    tmp_path, monkeypatch, status, code, ok
):
    from agent_py_agent.agent.tooling import shell

    record = SimpleNamespace(session_id="bg-summary", access_scope=None, store_root=str(tmp_path))
    monkeypatch.setattr(
        shell.process_registry, "status", lambda *_args: {"status": status, "exit_code": code}
    )
    result = _background_start_outcome(
        tool_name="run_command", record=record, log_path=tmp_path / "log"
    )
    assert result.ok is ok
    payload = json.loads(result.output)
    assert payload["status"] == status
    if code is not None:
        assert payload["exit_code"] == code


@_requires_background_launcher_identity
def test_other_pending_transaction_is_not_this_sessions_stop_commit(tmp_path):
    from agent_py_agent.agent.tooling.process_session_commit import (
        ProcessSessionCommitPendingError,
        ProcessSessionCommitReceipt,
    )

    request = managed_request(tmp_path)
    selected = launch._reservation(request, "bg-selected")
    other = {**launch._reservation(request, "bg-other"), "revision": 1, "stop_requested": True}
    error = ProcessSessionCleanupError(
        ProcessSessionCommitPendingError(
            ProcessSessionCommitReceipt("other-transaction", (other,), True)
        ),
        selected,
        (),
        False,
    )
    assert error.report["committed"] is False
    assert error.report["recovery_required"] is True
    assert error.report["recovery_transaction_id"] == "other-transaction"
    assert "transaction_id" not in error.report
    assert error.report["session_ids"] == ["bg-selected"]
    assert error.record == selected
    assert "bg-other" not in json.dumps(error.report)


@_requires_background_launcher_identity
def test_pending_stop_commit_is_reported_without_signalling_or_losing_receipt(
    tmp_path, monkeypatch
):
    from agent_py_agent.agent.tooling import process_session_commit as commit

    store, record = _bound_record(tmp_path)
    original = commit.write_json_file_atomic_unlocked

    def fail_record(path, payload):
        if path.name == f"{record['session_id']}.json":
            raise OSError("record install interrupted")
        return original(path, payload)

    monkeypatch.setattr(commit, "write_json_file_atomic_unlocked", fail_record)
    monkeypatch.setattr(
        cleanup_module,
        "_terminate_frozen_instances",
        lambda *_args: pytest.fail("must recover authority before signals"),
    )
    with pytest.raises(ProcessSessionCleanupError) as caught:
        stop_process_session(store, record)
    assert caught.value.report["committed"] is True
    assert caught.value.report["recovery_required"] is True
    assert caught.value.report["transaction_id"]
    assert caught.value.report["termination_receipts"] == []
    assert caught.value.record["stop_requested"]
    monkeypatch.setattr(commit, "write_json_file_atomic_unlocked", original)
    assert store.load(record["session_id"]).record["stop_requested"]


@_requires_background_launcher_identity
def test_refresh_failure_does_not_escape_tool_or_use_running_cache(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
    from agent_py_agent.agent.tooling.process_sessions import ProcessSessionTool

    request = managed_request(tmp_path)
    store = ProcessSessionStore(process_session_store_root(tmp_path, tmp_path))
    record = launch._reservation(request, "bg-unobserved")
    record.update(
        pid=99999998,
        pid_birth_token="missing-host",
        child_launch_started=True,
        child_pid=99999999,
        child_pid_birth_token="missing-child",
        started_at=time.time(),
        status="running",
    )
    store.write(record)
    original = ProcessSessionTransaction.write

    def fail_unknown(self, payload):
        if payload["status"] == "unknown":
            raise OSError("unknown observation save unavailable")
        return original(self, payload)

    monkeypatch.setattr(ProcessSessionTransaction, "write", fail_unknown)
    result = ProcessSessionTool(tmp_path, tmp_path).execute(
        {
            "action": "status",
            "session_id": record["session_id"],
            "__run_scope": {
                "owner_id": "owner-test",
                "session_id": "thread-test",
                "owner_home": str(tmp_path),
            },
        }
    )
    assert result.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    # status 是只读动作：刷新失败时什么都没写、也没有外部副作用，按新合同是「已知没开始」而不是「结果未知」。
    assert result.effect_outcome == "not_started"
    assert result.result_envelope["load_error"]["error_type"] == "OSError"


@_requires_background_launcher_identity
def test_no_host_created_can_be_stopped_again_only_with_cleanup_proof(tmp_path):
    calls = []

    def authority():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("revoked before host")

    request = managed_request(tmp_path, authority_check=authority)
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(request)
    record = caught.value.record
    assert record["pid"] == 0 and record["status"] == "not_started"
    assert stop_process_session(ProcessSessionStore(request.store_root), record).confirmed


@_requires_background_launcher_identity
def test_other_owners_corrupt_store_does_not_break_new_handoff(tmp_path):
    registry = ProcessRegistry()
    old_store, old_record = _bound_record(tmp_path / "old", "exited")
    assert registry.get(old_record["session_id"], store_root=old_store.root).is_terminal()
    (old_store.root / ".process-sessions.redo.json").write_text("broken other store")
    hosted = launch.start_background_process(managed_request(tmp_path / "new"))
    try:
        record = registry.attach(hosted.record, hosted.process, hosted.store_root)
        assert record.status == "running"
    finally:
        assert registry.kill(hosted.record["session_id"], store_root=hosted.store_root)["termination"]["confirmed"]


# 回归（HC-2 20261209）：启动等待原先固定 3 秒，CI 负载下宿主冷启动更慢，交接前就放弃（exact-read 用例的
#   _StartupAuthorityTimeout）。调用方没给窗口、请求也没带期限时用宽上限；屏障把宿主发布 running 拖过 3 秒仍须交接。
@_requires_background_launcher_identity
def test_default_startup_wait_adopts_host_slower_than_three_seconds(tmp_path, monkeypatch):
    barrier = delay_first_host_startup(monkeypatch, hold_seconds=3.5)
    try:
        hosted = launch.start_background_process(managed_request(tmp_path, code='print("adopted", flush=True)'))
        assert hosted.process.wait(timeout=60) == 0
    finally:
        for holder in barrier.holders:
            holder.join()
    assert barrier.statuses == ["starting"], "屏障须落在宿主发布 running 之前"
    record = launch.ProcessSessionStore(hosted.store_root).load(hosted.record["session_id"]).record
    assert hosted.record["handoff_confirmed"] and record["status"] == "exited" and record["exit_code"] == 0


# 宽窗口不能拖慢死宿主：宿主解释器起不来立刻退出，启动按出生身份当轮判定失败并结清预留，不等满默认窗口。
@_requires_background_launcher_identity
def test_default_startup_wait_still_fails_fast_for_dead_host(tmp_path):
    request = managed_request(tmp_path, env={**os.environ, "PYTHONHOME": str(tmp_path / "missing-python-home")})
    started = time.monotonic()
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(request)
    assert time.monotonic() - started < launch.BACKGROUND_START_DEFAULT_WAIT_SECONDS / 3
    error = caught.value
    assert error.process is not None and error.cleanup_confirmed and error.record["status"] == "not_started"


# 回归（HC-2 20261209）：启动方等到期放弃后原先不写回原记录，宿主未登记的预留永远停在 starting（死宿主回收按启动方
#   仍活而不接手；本地复现 26/28）。屏障占住 Store 锁越过短窗口，启动方先按出生身份终止宿主、之后才放行，
#   有界锁等待内须写停止意图并把原预留结清成 not_started，清理确认。
@_requires_background_launcher_identity
def test_abandoned_startup_settles_reservation_instead_of_leaving_starting(tmp_path, monkeypatch):
    release = threading.Event()
    barrier = delay_first_host_startup(monkeypatch, hold_seconds=30, release=release)
    terminate = launch.terminate_process_tree

    def release_after_giving_up(*args, **kwargs):
        receipt = terminate(*args, **kwargs)
        release.set()
        for holder in barrier.holders:
            holder.join()
        return receipt

    monkeypatch.setattr(launch, "terminate_process_tree", release_after_giving_up)
    try:
        with pytest.raises(launch.BackgroundLaunchError) as caught:
            launch.start_background_process(managed_request(tmp_path), startup_timeout_seconds=0.5)
    finally:
        release.set()
        for holder in barrier.holders:
            holder.join()
    error = caught.value
    assert isinstance(error.cause, TimeoutError) and barrier.statuses == ["starting"]
    record = launch.ProcessSessionStore(tmp_path / "authority").load(error.record["session_id"]).record
    assert record["status"] == "not_started" and record["stop_requested"] and error.cleanup_confirmed, record


# 回归（HC2R Finding 4）：启动入口须只计算一次绝对截止时间并贯穿准入、预留、派生、观察与最终交接，
#   不能在准入消耗部分预算后又按完整相对窗口重新起算；覆盖 TUI 与飞书两类 owner。
@pytest.mark.parametrize("owner_id", ["local/main", "feishu:ou_synthetic_owner"])
def test_single_startup_deadline_deducts_admission_for_injected_launcher(tmp_path, monkeypatch, owner_id):
    import inspect
    from unittest.mock import Mock

    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope

    now = [100.0]
    monkeypatch.setattr(launch.time, "monotonic", lambda: now[0])
    req = managed_request(
        tmp_path,
        access_scope=ProcessAccessScope(owner_id, "thread-test", str(tmp_path)),
        deadline_monotonic=101.0,
        authority_check=lambda: now.__setitem__(0, 100.8),
    )
    hosted = launch.HostedBackgroundProcess(
        SimpleNamespace(wait=lambda **_kw: 0),
        {"session_id": "bg-fake", "pid": 0, "started_at": 0, "status": "exited", "exit_code": 0},
        req.store_root,
    )
    backend = Mock(return_value=hosted)
    inspect.unwrap(launch.start_background_process)(req, launcher=backend)
    assert backend.call_args.kwargs["startup_timeout_seconds"] == pytest.approx(0.2)


def test_single_startup_deadline_bounds_native_observation_and_final_handoff(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(launch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(launch.time, "sleep", lambda dt: now.__setitem__(0, now[0] + dt))

    calls = [0]

    def slow_authority():
        calls[0] += 1
        if calls[0] == 2:
            now[0] = 100.8  # 预留与派生消耗 0.8s，仅剩 0.2s 预算

    fake_proc = SimpleNamespace(pid=731, poll=lambda: None)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(launch, "capture_process_birth_token", lambda pid: f"birth:{pid}")
    monkeypatch.setattr(launch, "_process_instance_terminated", lambda *a: False)
    monkeypatch.setattr(
        launch,
        "terminate_process_tree",
        lambda *a, **k: ProcessTerminationReceipt("SIGTERM", True, -15, 1),
    )

    orig_tx = ProcessSessionStore.transaction
    observe_polls = [0]

    @contextmanager
    def tx_publishes_running_near_deadline(self, *a, **kw):
        with orig_tx(self, *a, **kw) as tx:
            if kw.get("wait_check") is not None and calls[0] >= 2:
                observe_polls[0] += 1
                if observe_polls[0] == 7:
                    for path in self.root.glob("bg-*.json"):
                        rec = tx.load(path.stem)
                        if rec and rec["status"] == "starting":
                            tx.write({
                                **rec,
                                "status": "running",
                                "pid": 731,
                                "pid_birth_token": "birth:731",
                                "child_pid": 732,
                                "child_pid_birth_token": "birth:732",
                                "child_launch_started": True,
                                "started_at": 1.0,
                            })
            yield tx

    monkeypatch.setattr(ProcessSessionStore, "transaction", tx_publishes_running_near_deadline)
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(
            managed_request(tmp_path, authority_check=slow_authority),
            startup_timeout_seconds=1.0,
        )
    assert isinstance(caught.value.cause, TimeoutError)
    assert now[0] <= 101.05


def test_final_handoff_transaction_obeys_same_startup_deadline(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(launch.time, "monotonic", lambda: now[0])
    fake_proc = SimpleNamespace(pid=731, poll=lambda: None)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(launch, "capture_process_birth_token", lambda pid: f"birth:{pid}")
    monkeypatch.setattr(launch, "_process_instance_terminated", lambda *a: False)
    monkeypatch.setattr(
        launch,
        "terminate_process_tree",
        lambda *a, **k: ProcessTerminationReceipt("SIGTERM", True, -15, 1),
    )

    orig_tx = ProcessSessionStore.transaction
    observed_wait_checks = []
    phase = {"after_observe": False}

    def fake_observe(store, session_id, pid, birth, timeout):
        with orig_tx(store) as tx:
            rec = tx.load(session_id)
            tx.write({
                **rec,
                "status": "running",
                "pid": pid,
                "pid_birth_token": birth,
                "child_pid": 732,
                "child_pid_birth_token": "birth:732",
                "child_launch_started": True,
                "started_at": 1.0,
            })
        phase["after_observe"] = True

    @contextmanager
    def capture_handoff_tx(self, *a, **kw):
        if phase["after_observe"]:
            observed_wait_checks.append(kw.get("wait_check"))
            phase["after_observe"] = False
            if kw.get("wait_check") is not None:
                now[0] = 101.5
                kw["wait_check"]()
        with orig_tx(self, *a, **kw) as tx:
            yield tx

    monkeypatch.setattr(launch, "_observe_startup", fake_observe)
    monkeypatch.setattr(ProcessSessionStore, "transaction", capture_handoff_tx)
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(managed_request(tmp_path), startup_timeout_seconds=1.0)
    assert observed_wait_checks and observed_wait_checks[0] is not None
    assert isinstance(caught.value.cause, TimeoutError)


# 回归（HC2R Finding 7）：放弃启动后的 0.5s 结清上限只能覆盖等 Store 锁的时间，且须在锁外终止进程之后重新起算；
#   终止耗时超过 0.5s 时，无竞争的最终写回绝不能被提前放弃而留下 starting/stop_requested 僵尸预留。
@pytest.mark.parametrize("owner_id", ["local/main", "feishu:ou_synthetic_owner"])
def test_slow_reap_outside_lock_does_not_strand_unbound_reservation(tmp_path, monkeypatch, owner_id):
    from agent_py_agent.agent.tooling import process_session_store as store_mod
    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope

    now = [100.0]
    monkeypatch.setattr(launch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(store_mod.time, "monotonic", lambda: now[0])

    fake_proc = SimpleNamespace(pid=731, poll=lambda: None)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(launch, "capture_process_birth_token", lambda pid: f"birth:{pid}")
    monkeypatch.setattr(
        launch,
        "_observe_startup",
        lambda *a, **k: (_ for _ in ()).throw(launch._StartupAuthorityTimeout("forced authority timeout")),
    )

    first = [True]

    def slow_kill(*a, **k):
        now[0] += 0.6
        if first[0]:
            first[0] = False
            return ProcessTerminationReceipt("identity_unavailable", False, None, 0, (731,))
        return ProcessTerminationReceipt("SIGTERM", True, -15, 1)

    monkeypatch.setattr(launch, "terminate_process_tree", slow_kill)
    req = managed_request(
        tmp_path,
        access_scope=ProcessAccessScope(owner_id, "thread-test", str(tmp_path)),
    )
    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(req)
    saved = ProcessSessionStore(tmp_path / "authority").load(caught.value.record["session_id"]).record
    assert saved["status"] == "not_started"
    assert saved["stop_requested"] is True
    assert caught.value.cleanup_confirmed is True


def test_slow_reap_outside_lock_does_not_strand_bound_host_record(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import process_session_store as store_mod

    now = [100.0]
    monkeypatch.setattr(launch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cleanup_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(store_mod.time, "monotonic", lambda: now[0])

    fake_proc = SimpleNamespace(pid=731, poll=lambda: None)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(launch, "capture_process_birth_token", lambda pid: f"birth:{pid}")

    def bind_then_timeout(store, session_id, pid, birth, timeout):
        with store.transaction() as tx:
            rec = tx.load(session_id)
            tx.write({**rec, "pid": pid, "pid_birth_token": birth})
        raise launch._StartupAuthorityTimeout("forced authority timeout")

    monkeypatch.setattr(launch, "_observe_startup", bind_then_timeout)
    monkeypatch.setattr(
        launch,
        "terminate_process_tree",
        lambda *a, **k: ProcessTerminationReceipt("identity_unavailable", False, None, 0, (731,)),
    )

    def slow_frozen_kill(*a, **k):
        now[0] += 0.6
        return (ProcessTerminationReceipt("SIGTERM", True, -15, 1),)

    monkeypatch.setattr(cleanup_module, "_terminate_frozen_instances", slow_frozen_kill)
    monkeypatch.setattr(cleanup_module, "_process_instance_terminated", lambda *a: True)

    with pytest.raises(launch.BackgroundLaunchError) as caught:
        launch.start_background_process(managed_request(tmp_path))
    saved = ProcessSessionStore(tmp_path / "authority").load(caught.value.record["session_id"]).record
    assert saved["status"] == "not_started"
    assert saved["stop_requested"] is True
    assert caught.value.cleanup_confirmed is True


# 回归（HC2R Finding 5）：其它线程/进程占住 .process-sessions.lock 期间，若宿主已按出生身份退出，
#   锁等待回调须在不取锁前提下探测存活并快速失败，不得空等满 30 秒默认启动上限。
def test_dead_host_fails_fast_during_contended_lock_wait(monkeypatch):
    import itertools

    ticks = itertools.count()
    monkeypatch.setattr(launch.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(launch, "_process_instance_terminated", lambda *a: True)

    @contextmanager
    def busy(*, wait_check):
        while True:
            wait_check()
        yield

    with pytest.raises((OSError, RuntimeError)):
        launch._observe_startup(SimpleNamespace(transaction=busy), "bg-dead", 731, "731", 30)
    assert next(ticks) < 10


@_requires_background_launcher_identity
def test_dead_host_under_real_store_lock_contention_fails_fast_without_waiting_default_window(
    tmp_path, monkeypatch
):
    request = managed_request(
        tmp_path,
        env={**os.environ, "PYTHONHOME": str(tmp_path / "missing-python-home")},
    )
    observed = launch._observe_startup
    code = """import sys
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
print("ready", flush=True)
if sys.stdin.readline().strip() == "lock":
    with ProcessSessionStore(sys.argv[1]).transaction():
        print("held", flush=True)
        sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(request.store_root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert holder.stdout.readline().strip() == "ready"
            started = []

            def hold_during_observation(store, session_id, pid, birth, timeout):
                holder.stdin.write("lock\n")
                holder.stdin.flush()
                assert holder.stdout.readline().strip() == "held"
                started.append(time.monotonic())
                return observed(store, session_id, pid, birth, timeout)

            monkeypatch.setattr(launch, "_observe_startup", hold_during_observation)
            with pytest.raises(launch.BackgroundLaunchError) as caught:
                launch.start_background_process(request)
            elapsed = time.monotonic() - started[0]
            assert elapsed < 5.0, f"dead host under lock contention waited {elapsed:.2f}s"
            assert holder.poll() is None
            assert isinstance(caught.value.cause, RuntimeError)
        finally:
            holder.stdin.close()
            holder.wait(timeout=5)


# 回归（HC2R Finding 9）：delay_first_host_startup 的屏障须无缝衔接派生阶段持有的 Store 锁，
#   即使主线程进入 _observe_startup 前被调度延迟，宿主也无法先一步发布 running/exited。
@_requires_background_launcher_identity
@pytest.mark.parametrize("inject_mode", ["host_first", "sleep_before_observe"])
def test_startup_barrier_is_deterministic_despite_parent_scheduling_delay(tmp_path, monkeypatch, inject_mode):
    barrier = delay_first_host_startup(
        monkeypatch,
        hold_seconds=0.0 if inject_mode == "host_first" else 0.5,
    )
    wrapped = launch._observe_startup

    def delayed_observe(store, sid, *args):
        if inject_mode == "host_first":
            end = time.monotonic() + 5
            while store.load(sid).record["status"] == "starting" and time.monotonic() < end:
                time.sleep(0.01)
        else:
            time.sleep(0.3)
        return wrapped(store, sid, *args)

    monkeypatch.setattr(launch, "_observe_startup", delayed_observe)
    try:
        hosted = launch.start_background_process(managed_request(tmp_path, code="pass"))
        assert hosted.process.wait(timeout=10) == 0
    finally:
        for holder in barrier.holders:
            holder.join()
    assert barrier.statuses == ["starting"]
