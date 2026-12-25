"""Three-run self-stability, committed baseline equality and independent invariant checks."""
from __future__ import annotations

import difflib
import json
import os
import subprocess
import sys
import time
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists

from .normalize import assert_invariants, normalize
from .recorder import Recorder
from .replayer import (
    Replayer,
    ReplayGatewayProcess,
    _child_worker_exited,
    _in_process_child_lease_finished,
    replay,
)

HERE = Path(__file__).parent
SCENARIOS = [json.loads(path.read_text()) for path in sorted((HERE / "scenarios").glob("*.json"))]


def _atomic_temporary(name):
    """只排除原子发表的暂存名，正式账本、锁和其它隐藏文件仍是证据。"""
    return any(fnmatchcase(name, pattern) for pattern in (".persona-ledger-*", ".persona-snapshot-*", "*.tmp", "*.tmp.*", ".tmp-*"))


def replay_paths(root, pattern):
    """在进入暂存目录前剪枝；只有本根内暂存项自然消失可以忽略。"""
    root = Path(root)

    def onerror(error):
        if isinstance(error, FileNotFoundError) and error.filename is not None:
            path = Path(error.filename)
            if path.is_relative_to(root) and any(_atomic_temporary(part) for part in path.relative_to(root).parts):
                return
        raise error

    for directory, directories, files in os.walk(root, onerror=onerror):
        directories[:] = [name for name in directories if not _atomic_temporary(name)]
        for name in (*directories, *files):
            if not _atomic_temporary(name) and fnmatchcase(name, pattern):
                yield Path(directory) / name


@pytest.fixture(autouse=True)
def atomic_snapshot_paths(tmp_path, monkeypatch):
    """只适配当前 golden 临时根内的观察扫描，不改变子进程或共享回放器。"""
    original = Path.rglob

    def snapshot_rglob(root, pattern, *args, **kwargs):
        if (root.is_relative_to(tmp_path) and isinstance(pattern, str)
                and "/" not in pattern and not args and not kwargs):
            return replay_paths(root, pattern)
        return original(root, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", snapshot_rglob)


# LLM: Capabilities use the existing root marker; no local try/skip or expected-failure path masks a golden failure.
# 函数用途: Build one collected test per declared scenario with its exact capability requirements.
def scenario_parameters():
    fixture = json.loads((HERE.parent / "slo" / "slo_targets.json").read_text())["fixture"]
    rows = []
    for scenario in SCENARIOS:
        capabilities = list(scenario["required_capabilities"])
        # Linux 后台命令还需实际创建 bwrap 命名空间，能力不足沿根 conftest 的统一门处理。
        if (sys.platform.startswith("linux") and "background_launcher_identity" in capabilities
                and "linux_bwrap" not in capabilities):
            capabilities.append("linux_bwrap")
        marks = [pytest.mark.sandbox_capability(*capabilities)] if capabilities else []
        # 用例预算只有场景声明一份权威；pytest 总门另留既有清理余量，覆盖 CLI 的默认 60 秒。
        marks.append(pytest.mark.timeout(scenario["deadline_seconds"] * scenario["repetitions"] + fixture["teardown_seconds"]))
        rows.append(pytest.param(scenario, id=scenario["id"], marks=marks))
    return rows


# LLM: 更新只写稳定回放；旧基线也先核原哈希再应用同一幂等归一规则，不重录未解释的产品差异。
# 函数用途: Replay the same Gateway scenario three times and compare it with the committed oracle.
@pytest.mark.parametrize("scenario", scenario_parameters())
def test_golden_replay(tmp_path, golden_parameters, scenario, record_property):
    started = time.monotonic()
    traces = []
    for index in range(scenario["repetitions"]):
        replay_started = time.monotonic()
        trace = replay(tmp_path / f"run-{index}", scenario, golden_parameters)
        assert time.monotonic() - replay_started < scenario["deadline_seconds"], "single replay exceeded its CI deadline"
        assert_invariants(trace, scenario["expected_effects"], scenario["forbidden_effects"])
        traces.append(trace)
    assert len(traces) == 3, "the golden contract requires exactly three consecutive runs"
    for trace in traces[1:]:
        assert trace == traces[0], _difference(traces[0], trace)
    expected = HERE / "expected" / f"{scenario['id']}.json"
    if os.environ.get("MY_AGENT_GOLDEN_UPDATE") == "1":
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_text(json.dumps(traces[0], ensure_ascii=False, indent=2) + "\n")
    assert expected.is_file(), f"missing committed baseline: {expected.name}; explicit MY_AGENT_GOLDEN_UPDATE=1 is required"
    baseline = normalize(json.loads(expected.read_text()))
    assert_invariants(baseline, scenario["expected_effects"], scenario["forbidden_effects"])
    assert traces[0] == baseline, _difference(baseline, traces[0])
    elapsed = time.monotonic() - started
    record_property("golden_runtime_seconds", elapsed)
    assert elapsed < scenario["deadline_seconds"] * scenario["repetitions"], f"scenario exceeded its CI deadline: {elapsed}"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario["id"])
def test_observation_budget_preserves_ci_headroom_and_polling(tmp_path, golden_parameters, scenario):
    # 实际 Replayer 已扩大观察预算；固定这条合同，避免新调用入口退回共享 SLO 的短预算。
    player = Replayer(tmp_path, scenario, golden_parameters)
    try:
        assert player.bounds["condition_seconds"] >= 20.0
        assert player.bounds["poll_seconds"] == golden_parameters["poll_seconds"]
        assert all(entry["deadline_seconds"] > player.bounds["condition_seconds"]
                   for entry in player.provider.script if entry.get("wait_for_release"))
    finally:
        player.provider.close()


def test_replayer_reads_committed_terminal_after_loose_file_is_packed(tmp_path):
    from agent_py_agent.agent.gateway_parts import recovery
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
        start_gateway_terminal_packing,
    )

    paths = gateway_paths_from_root(tmp_path)
    start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    request_id = "committed-request"
    submitted = {"id": request_id, "execution_attempt_id": "attempt", "lease_epoch": 1,
                 "conversation_claim": {"thread_id": "thread"}}
    response = {"id": request_id, "ok": True, "status": "done", "ended_at": time.time()}
    terminal = recovery._terminal_gateway_request_payload(request_id, submitted, response)
    name = f"{request_id}.json"
    canonical = recovery._commit_gateway_terminal_request(paths, paths.processing / name, paths.done, request_id, terminal)
    write_json_file_atomic(paths.responses / name, response)
    recovery.mark_gateway_terminal_projection_complete(paths, request_id, response)
    assert not os.path.lexists(canonical)

    player = SimpleNamespace(gateway=SimpleNamespace(paths=lambda: paths))
    observed = Replayer.payload(player, request_id, terminal=True)
    assert observed["terminal_response"] == terminal["terminal_response"]
    assert Replayer.fence(player, observed) == {"request_id": request_id, "thread_id": "thread",
                                              "execution_attempt_id": "attempt", "lease_epoch": 1}
    paths.inbox.mkdir(parents=True, exist_ok=True)
    (paths.inbox / name).write_text(json.dumps({"id": request_id, "status": "queued"}))
    assert Replayer.payload(player, request_id) == observed


# LLM: Diffs compare actual structured traces; no values are stripped to make a mismatch pass.
# 函数用途: Render an inspectable unified diff for a baseline or stability failure.
def _difference(expected, actual):
    before = json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    after = json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    return "\n".join(difflib.unified_diff(before, after, fromfile="expected", tofile="actual"))


@pytest.mark.parametrize("staging_name", [".persona-ledger-deadbeef", "write.tmp", "write.tmp.123", ".tmp-123"])
def test_recorder_ignores_atomic_staging_directories(tmp_path, staging_name):
    home = tmp_path / "home"
    message = {"message_id": "one", "role": "assistant", "content": "committed", "created_at": 1}
    for directory in (home / "messages", home / staging_name / "messages"):
        directory.mkdir(parents=True)
        (directory / "thread.jsonl").write_text(json.dumps(message) + "\n")
    recorder = Recorder(tmp_path / "evidence")
    paths = SimpleNamespace(**{name: home / name for name in ("processing", "done", "failed")})
    recorder.session_and_tools(home, paths, {"thread_id": "thread", "request_id": "request"})
    assert [event["content"] for event in recorder.events] == ["committed"]


@pytest.mark.parametrize("staging_name", [".persona-ledger-deadbeef", ".persona-snapshot-deadbeef"])
def test_replay_scan_does_not_enter_disappearing_atomic_directory(tmp_path, monkeypatch, staging_name):
    home = tmp_path / "home"
    root = home / "gateway"
    root.mkdir(parents=True)
    (root / "gateway_state.json").write_text("{}")
    staging = home / staging_name
    staging.mkdir()
    entered = []
    scandir = os.scandir

    def disappear(path):
        if Path(path) == staging:
            entered.append(path)
            staging.rmdir()
        return scandir(path)

    monkeypatch.setattr(os, "scandir", disappear)
    paths = ReplayGatewayProcess.paths(SimpleNamespace(home=home))
    assert paths.root == root
    assert entered == [], "golden scans must prune atomic directories before descent"


def test_replay_paths_preserves_committed_files_and_ignores_temporary_files(tmp_path):
    committed = {"persona_ledger.json", ".hidden.json", "write.tmpish", "versions.jsonl.lock"}
    temporary = {".persona-ledger-123", "write.tmp", "write.tmp.123", ".tmp-123"}
    for name in committed | temporary:
        (tmp_path / name).write_text(name)
    paths = list(replay_paths(tmp_path, "*"))
    assert {path.name: path.read_text() for path in paths} == {name: name for name in committed}


@pytest.mark.parametrize("name,error_type,ignored", [
    (".persona-ledger-123", FileNotFoundError, True),
    (".persona-snapshot-123", FileNotFoundError, True),
    (".persona-snapshot-123", PermissionError, False),
    ("write.tmp", FileNotFoundError, True),
    ("write.tmp.123", FileNotFoundError, True),
    (".tmp-123", FileNotFoundError, True),
    ("messages", FileNotFoundError, False),
    (".persona-ledger-123", PermissionError, False),
])
def test_replay_scan_only_ignores_missing_atomic_paths(tmp_path, monkeypatch, name, error_type, ignored):
    committed = tmp_path / "gateway_state.json"
    committed.write_text("{}")
    walk = os.walk
    error = error_type(2, "injected scan failure", str(tmp_path / name))

    def scan(root, *, onerror):
        onerror(error)
        yield from walk(root, onerror=onerror)

    monkeypatch.setattr(os, "walk", scan)
    if ignored:
        assert list(replay_paths(tmp_path, "gateway_state.json")) == [committed]
    else:
        with pytest.raises(error_type) as raised:
            list(replay_paths(tmp_path, "gateway_state.json"))
        assert raised.value is error


def test_recorder_does_not_hide_missing_committed_evidence(tmp_path, monkeypatch):
    home = tmp_path / "home"
    directory = home / "messages"
    directory.mkdir(parents=True)
    committed = directory / "thread.jsonl"
    committed.write_text("{}")
    read_text = Path.read_text
    missing = []

    def disappear(path, *args, **kwargs):
        if path == committed:
            path.unlink()
            missing.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", disappear)
    recorder = Recorder(tmp_path / "evidence")
    paths = SimpleNamespace(**{name: home / name for name in ("processing", "done", "failed")})
    with pytest.raises(FileNotFoundError):
        recorder.session_and_tools(home, paths, {"thread_id": "thread", "request_id": "request"})
    assert missing == [committed]


def test_replay_scan_still_requires_one_authoritative_gateway_state(tmp_path):
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "gateway_state.json").write_text("{}")
    with pytest.raises(AssertionError):
        ReplayGatewayProcess.paths(SimpleNamespace(home=tmp_path))


def test_snapshot_filter_keeps_other_roots_on_the_original_glob(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-golden")
    temporary = outside / "write.tmp"
    temporary.write_text("outside this replay")
    assert list(outside.rglob("*.tmp")) == [temporary]
    (tmp_path / "write.tmp").write_text("atomic staging")
    assert list(tmp_path.rglob("*.tmp")) == []


@pytest.mark.sandbox_capability("ps", "background_launcher_identity")
def test_child_terminal_state_waits_for_exact_owned_worker_exit():
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token

    process = subprocess.Popen([sys.executable, '-c', 'import sys;sys.stdin.buffer.read()'],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        child = {'id': 'child', 'status': 'DONE', 'runner_active_attempt_id': '', 'attributes': {
            'runner_session': {'schema_version': 'runner_session_pool.v1', 'run_id': 'child',
                'attempt_id': 'attempt', 'launch_id': 'launch', 'worker_pid': process.pid,
                'worker_birth_token': capture_process_birth_token(process.pid),
                'status': 'completed', 'in_process': False}}}
        assert child['attributes']['runner_session']['worker_birth_token']
        assert not _child_worker_exited(child), '终态时真实worker仍活着，不能提前推进下一ask'
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        assert _child_worker_exited(child)
        session = child['attributes']['runner_session']
        for key, invalid in (('run_id', 'other'), ('attempt_id', ''), ('launch_id', ''),
                             ('worker_pid', True), ('worker_birth_token', ''),
                             ('status', 'running'), ('in_process', True)):
            original = session[key]
            session[key] = invalid
            assert not _child_worker_exited(child), key
            session[key] = original
        child['runner_active_attempt_id'] = 'new-attempt'
        assert not _child_worker_exited(child)
        del child['runner_active_attempt_id']
        assert not _child_worker_exited(child)
    finally:
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        process.wait(timeout=5)


def test_in_process_child_needs_the_exact_finished_gateway_lease():
    child = {"id": "child", "status": "DONE", "runner_active_attempt_id": "", "attributes": {
        "runner_session": {"schema_version": "runner_session_pool.v1", "run_id": "child",
                           "attempt_id": "attempt", "launch_id": "launch", "worker_pid": os.getpid(),
                           "worker_birth_token": "gateway-birth", "status": "completed", "in_process": True,
                           "started_at": 1.0, "ended_at": 2.0},
        "runtime_authority": {"attempt_id": "attempt"},
        "background_start": {"status": "finished", "attempt_id": "attempt", "launch_id": "launch"},
    }}

    def finished(**identity):
        return _in_process_child_lease_finished(
            child, **{"gateway_pid": os.getpid(), "gateway_birth_token": "gateway-birth", **identity},
        )

    assert finished() and not _child_worker_exited(child)
    assert not finished(gateway_pid=os.getpid() + 1)
    assert not finished(gateway_birth_token="other") and not finished(gateway_birth_token="")
    child["runner_active_attempt_id"] = "later"
    assert not finished()
    child["runner_active_attempt_id"] = ""
    for group, key, wrong in (("runner_session", "status", "running"), ("runner_session", "ended_at", 0),
                              ("runtime_authority", "attempt_id", "other"),
                              ("background_start", "status", "running"),
                              ("background_start", "launch_id", "other")):
        record = child["attributes"][group]
        original = record[key]
        record[key] = wrong
        assert not finished(), (group, key)
        record[key] = original


def test_replay_gateway_prepares_real_private_credential_before_start(tmp_path, golden_parameters):
    from agent_py_agent.agent.gateway_parts.local_client_token import (
        load_local_client_credential,
        local_client_credential_path,
    )
    from agent_py_agent.tests.support.ci_authenticated_gateway import seed_gateway_credential

    player = Replayer(tmp_path, SCENARIOS[0], golden_parameters)
    try:
        player.provider.start()
        gateway = ReplayGatewayProcess(tmp_path / "gateway", player.provider, golden_parameters)
        assert gateway.proc is None
        path = local_client_credential_path(gateway.home)
        before = path.read_bytes()
        credential = load_local_client_credential(gateway.home)
        assert gateway.headers()["X-Gateway-Token"] == credential
        assert seed_gateway_credential(gateway.home) == credential
        assert path.read_bytes() == before, "宿主重复准备不得轮换凭据"
    finally:
        player.provider.close()


def _model_posts(trace):
    return [row for row in trace if row["source"] == "provider" and row["kind"] == "model_request" and not row["is_probe"]]


# W3 D4: a crash during a model wait is retried only when the attempt has started no mutating tool;
# once a write has run, the original fence must stay uncertain and nothing is replayed.
@pytest.mark.sandbox_capability("ps", "background_launcher_identity")
def test_restart_after_provider_post_with_started_effect_stays_uncertain_without_replay(tmp_path, golden_parameters):
    source = next(row for row in SCENARIOS if row["id"] == "restart_mid_processing_recovery")
    ask, restart, complete = source["steps"]
    command = "\"{{PYTHON}}\" -c \"from pathlib import Path;f=Path('{{OWNER_HOME}}/restart-effect').open('a');f.write('x');f.close()\""
    scenario = {
        **source,
        "steps": [
            {**ask, "wait": "provider_request", "provider_call": 2},
            {**restart, "boundary": "after_provider_post"},
            {**complete, "uncertain": True},
        ],
        "fake_model_script": [
            {"tool_calls": [{"id": "fixture-effect", "type": "function", "function": {
                "name": "run_command", "arguments": json.dumps({"command": command, "working_dir": "{{OWNER_HOME}}"})}}]},
            {"wait_for_release": True},
        ],
    }
    root = tmp_path / "effect-after-post"
    trace = replay(root, scenario, golden_parameters)
    assert_invariants(trace, {"im_send": 0}, scenario["forbidden_effects"])
    [start] = [row for row in trace if row["source"] == "queue" and row["kind"] == "attempt_start"]
    [terminal] = [row for row in trace if row["source"] == "queue" and row["kind"] == "attempt_terminal"]
    assert terminal["execution_attempt_id"] == start["execution_attempt_id"]
    assert terminal["lease_epoch"] == start["lease_epoch"]
    assert len(_model_posts(trace)) == 2
    assert (root / "gateway" / "home" / "owners" / "local" / "main" / "restart-effect").read_text() == "x"


@pytest.mark.sandbox_capability("ps", "background_launcher_identity")
def test_restart_after_provider_post_without_effects_requeues_once(tmp_path, golden_parameters):
    source = next(row for row in SCENARIOS if row["id"] == "restart_mid_processing_recovery")
    ask, restart, complete = source["steps"]
    scenario = {
        **source,
        "steps": [
            {**ask, "wait": "provider_request"},
            {**restart, "boundary": "after_provider_post", "requeue": True},
            complete,
        ],
        "fake_model_script": [{"wait_for_release": True}, {"wait_for_release": "replacement-after-restart"}],
    }
    trace = replay(tmp_path / "requeue-after-post", scenario, golden_parameters)
    assert_invariants(trace, scenario["expected_effects"], scenario["forbidden_effects"])
    first, replacement = [row for row in trace if row["source"] == "queue" and row["kind"] == "attempt_start"]
    [terminal] = [row for row in trace if row["source"] == "queue" and row["kind"] == "attempt_terminal"]
    assert replacement["execution_attempt_id"] != first["execution_attempt_id"]
    assert replacement["lease_epoch"] > first["lease_epoch"]
    assert (terminal["execution_attempt_id"], terminal["lease_epoch"], terminal["state"]) == (
        replacement["execution_attempt_id"], replacement["lease_epoch"], "done")
    assert len(_model_posts(trace)) == 2


@pytest.mark.parametrize("wrong", ["attempt", "epoch", "request", "thread"])
def test_history_preparation_rejects_wrong_crash_predecessor(tmp_path, wrong):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.recovery import _requeue_current_processing_locked
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.request_errors import ConversationPersistenceError
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    paths = gateway_paths_from_root(tmp_path / "wrong-predecessor")
    paths.processing.mkdir(parents=True)
    request_id, pending, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="isolated fixture"))
    claim = claim_request(paths, pending)
    assert claim is not None
    old_attempt = "old-exact-attempt"
    claim = replace(claim, lease_epoch=claim.lease_epoch + 1)
    row = read_json_file(claim.path)
    row["lease_epoch"] = claim.lease_epoch
    row["active_turn_recovery"] = {
        "schema_version": "gateway_active_turn_recovery.v1",
        "request_id": "wrong-request" if wrong == "request" else request_id,
        "dead_execution_attempt_id": old_attempt,
        "dead_lease_epoch": claim.lease_epoch if wrong == "epoch" else claim.lease_epoch - 1,
        "cause": "gateway_restart",
    }
    row["runtime_authority"] = {
        "schema_version": "gateway_runtime_authority.v1",
        "request_id": request_id,
        "gateway_execution_attempt_id": claim.execution_attempt_id if wrong == "attempt" else old_attempt,
        "task_id": "task", "run_id": "run", "agent_run_id": "agent-run", "attempt_id": "runtime-attempt",
    }
    row["conversation_claim"] = {
        "schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
        "task_id": f"gateway:{request_id}", "thread_id": "" if wrong == "thread" else "original-thread",
    }
    write_json_file_atomic(claim.path, row)
    before = kept_bytes(claim.path)
    with pytest.raises((DataCorruptionError, ConversationPersistenceError)):
        _requeue_current_processing_locked(
            paths, claim, time.time() + 1, conversation_store=object(), history_retry_limit=16,
        )
    assert kept_bytes(claim.path) == before
    assert not kept_exists(pending) and not kept_exists(paths.terminal / claim.path.name)


@pytest.mark.parametrize("legacy_claim", ["verified", "verified-lane", "wrong-attempt", "live"])
def test_legacy_restart_uses_original_durable_lane_epoch(tmp_path, legacy_claim):
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.recovery import (
        _active_turn_recovery_marker,
        _RecoveryContext,
        _requeue_current_processing_locked,
    )
    from agent_py_agent.agent.gateway_parts.request_binding import (
        GatewayTaskBindingWriter,
        _legacy_crash_predecessor_epoch,
        gateway_runtime_authority,
    )
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.request_errors import (
        GatewayHistoryRecoveryProofUnavailable,
    )
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth

    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.processing.mkdir(parents=True)
    request_id, pending, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="recovery fixture"))
    claim = claim_request(paths, pending)
    assert claim is not None
    store = ConversationStore(tmp_path / "conversation")
    thread = store.threads.create()
    thread_id = thread.thread_id
    task_id = f"gateway:{request_id}"
    old_attempt = "original-attempt"
    old = store.claims.acquire({
        "thread_id": thread_id, "task_id": task_id, "recover_same_task_only": True,
        "gateway_execution_identity": {
            "execution_attempt_id": "wrong-attempt" if legacy_claim == "wrong-attempt" else old_attempt,
            "lease_epoch": 1,
        },
    })
    assert old
    if legacy_claim != "live":
        _, old["owner_process"] = _old_birth(True)
        write_json_file_atomic(store.storage.background_claim_path(thread_id), old)
    row = read_json_file(claim.path)
    # The intervening transport attempts never took over the original conversation lease.
    from dataclasses import replace

    claim = replace(claim, lease_epoch=4)
    row.update(
        lease_epoch=claim.lease_epoch,
        active_turn_recovery={
            "schema_version": "gateway_active_turn_recovery.v1", "request_id": request_id,
            "dead_execution_attempt_id": old_attempt, "cause": "gateway_restart",
        },
        runtime_authority={
            "schema_version": "gateway_runtime_authority.v1", "request_id": request_id,
            "gateway_execution_attempt_id": old_attempt, "task_id": "task",
            "run_id": "run", "agent_run_id": "agent-run", "attempt_id": "runtime-attempt",
        },
        conversation_claim={
            "schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
            "task_id": task_id, "thread_id": thread_id,
        },
    )
    write_json_file_atomic(claim.path, row)
    if legacy_claim in ("wrong-attempt", "live"):
        before = kept_bytes(claim.path)
        with pytest.raises(GatewayHistoryRecoveryProofUnavailable):
            _legacy_crash_predecessor_epoch(row, request_id, thread_id, store)
        assert kept_bytes(claim.path) == before and not kept_exists(pending)
        return

    assert _legacy_crash_predecessor_epoch(row, request_id, thread_id, store) == 1
    assert GatewayTaskBindingWriter(claim.path, request_id, row, claim.execution_attempt_id).bind_conversation_claim(
        thread_id, legacy_dead_epoch=1,
    )
    assert read_json_file(claim.path)["active_turn_recovery"]["dead_lease_epoch"] == 1
    context = _RecoveryContext(time.time(), 8, 90, True, None, None)
    marker = _active_turn_recovery_marker(request_id, claim.execution_attempt_id, row, context)
    assert marker["dead_lease_epoch"] == 4
    assert marker["runtime_predecessor"] == {"execution_attempt_id": old_attempt, "lease_epoch": 1}
    successor = replace(claim, execution_attempt_id="successor", lease_epoch=5)
    row.update(lease_epoch=5, execution_attempt_id="successor", active_turn_recovery=marker)
    write_json_file_atomic(claim.path, row)
    assert gateway_runtime_authority(row, request_id) == row["runtime_authority"]
    if legacy_claim == "verified-lane":
        assert _requeue_current_processing_locked(
            paths, successor, time.time() + 1, preserve_priority=True, lane_deferred=True,
        )
    else:
        assert _requeue_current_processing_locked(
            paths, successor, time.time() + 1, conversation_store=store, history_retry_limit=16,
        )
    requeued = read_json_file(pending)
    assert requeued["runtime_authority"] == row["runtime_authority"]
    assert requeued["active_turn_recovery"]["runtime_predecessor"] == marker["runtime_predecessor"]
    assert requeued["conversation_claim"] == row["conversation_claim"]


@pytest.mark.parametrize("fault", [
    None, "other_operation", "other_request", "missing_proof", "unconfirmed", "deadline", "forbidden",
    "partial_manifest", "missing_manifest", "partial_manifest_deadline", "partial_completed",
    "unbound_prepared", "unbound_pending", "bound_pending_not_delivered", "unbound_claims_delivery",
    "unbound_pending_claims_exit", "bound_executing_claims_delivery", "rejected_pending", "wrong_initial_receipt",
    "binding_regressed",
])
def test_stop_ack_and_exit_follow_the_original_receipt(tmp_path, monkeypatch, fault):
    from . import replayer

    player = object.__new__(Replayer)
    player.recorder = Recorder(tmp_path / "http")
    player.stop_observations = Recorder(tmp_path / "control_status")
    player.gateway = SimpleNamespace(base_url="http://fixture", headers=lambda: {"X-Channel": "chat"})
    player.bounds = {"condition_seconds": 1.0, "poll_seconds": 0.01}
    player.requests, player.aliases = {"req": {}}, {"one": "req"}
    row = {"id": "req", "conversation_claim": {"thread_id": "thread"}, "execution_attempt_id": "attempt", "lease_epoch": 1}
    monkeypatch.setattr(player, "observe_start", lambda _request: row)
    proofs = dict.fromkeys(("cancel_delivered", "physical_exit", "terminal_committed", "capacity_released"), False)

    def receipt(state, delivered, evidence):
        return {"operation_id": "op", "receipt_id": "op", "request_id": "req", "kind": "stop", "ok": True,
                "control_state": state, "delivery_status": delivered,
                "details": {"convergence": {"proofs": evidence, "manifest_complete": True,
                                             "pending_count": int(state != "completed")}}}

    pending = receipt("stop_convergence_pending", "unknown", proofs)
    untrusted = fault in {"partial_manifest", "missing_manifest", "partial_manifest_deadline"}
    if untrusted:
        # 旧件会对已知子集给出全真和 accepted；必须等原操作返回可信的全范围清单。
        pending = receipt("stop_convergence_pending", "accepted", dict.fromkeys(proofs, True))
        convergence = pending["details"]["convergence"]
        if fault == "missing_manifest":
            del convergence["manifest_complete"]
        else:
            convergence["manifest_complete"] = False
    delivered = receipt("stop_convergence_pending", "accepted", {**proofs, "cancel_delivered": True})
    complete = receipt("completed", "accepted", dict.fromkeys(proofs, True))
    unbound_prepared = fault in {"unbound_prepared", "unbound_claims_delivery"}
    if unbound_prepared:
        pending.update(control_state="prepared", request_id="")
        pending.pop("details")
        if fault == "unbound_claims_delivery":
            pending["delivery_status"] = "accepted"
    if fault in {"unbound_pending", "unbound_pending_claims_exit", "bound_pending_not_delivered"}:
        pending["ok"] = False
        pending["details"]["convergence"]["manifest_complete"] = False
        if fault != "bound_pending_not_delivered":
            pending["request_id"] = ""
        if fault == "unbound_pending_claims_exit":
            pending["details"]["convergence"]["proofs"] = {**proofs, "physical_exit": True}
    if fault == "rejected_pending":
        pending["delivery_status"] = "rejected"
    if fault == "wrong_initial_receipt":
        pending["receipt_id"] = "another"
    if fault == "bound_executing_claims_delivery":
        pending = receipt("executing", "accepted", dict.fromkeys(proofs, True))
    if fault == "other_operation":
        complete.update(operation_id="another", receipt_id="another")
    elif fault == "other_request":
        complete["request_id"] = "successor"
    elif fault == "missing_proof":
        complete["details"]["convergence"]["proofs"]["capacity_released"] = False
    elif fault == "unconfirmed":
        complete["control_state"] = "physical_exit_unconfirmed"
    elif fault == "partial_completed":
        complete["details"]["convergence"]["manifest_complete"] = False
    elif fault == "binding_regressed":
        complete.update(control_state="executing", request_id="", delivery_status="unknown")
        complete.pop("details")
    responses = [(202, pending)]
    if unbound_prepared:
        responses.append((200, {**pending, "control_state": "executing"}))
    responses = iter([*responses, (200, delivered), (200, complete)])
    routes = []

    def request(_origin, path, body=None, *, headers, timeout):
        routes.append(path)
        if body is None:
            assert headers["X-Conversation-Id"] == "main"
        if body is None and fault == "partial_manifest_deadline":
            return 200, pending
        if len(routes) > 2 and fault == "deadline":
            return 200, delivered
        if len(routes) > 2 and fault == "forbidden":
            return 403, {"error_code": "FORBIDDEN"}
        return next(responses)

    monkeypatch.setattr(replayer, "json_request", request)
    step = {"action": "stop", "target": "one", "ref": "stop-one"}
    if fault in {"unbound_claims_delivery", "unbound_pending_claims_exit", "bound_executing_claims_delivery",
                 "rejected_pending", "wrong_initial_receipt"}:
        with pytest.raises(AssertionError):
            player.control(step)
        assert routes == ["/control"] and not player.requests["req"]
        return
    if fault == "partial_manifest_deadline":
        player.bounds["condition_seconds"] = 0.025
        with pytest.raises(AssertionError, match="observable condition deadline expired"):
            player.control(step)
        assert [event["kind"] for event in player.recorder.events] == ["request_sent", "stop_operation_accepted"]
        assert len(routes) > 1 and set(routes[1:]) == {"/control-status/op"}
        assert json.loads((player.stop_observations.root / "raw.jsonl").read_text().splitlines()[-1])["payload"]["body"] == pending
        return
    player.control(step)
    acknowledgement_routes = ["/control"] + ["/control-status/op"] * (2 if unbound_prepared else 1)
    assert routes == acknowledgement_routes
    assert [event["kind"] for event in player.recorder.events] == ["request_sent", "stop_operation_accepted", "stop_ack"]
    first = player.recorder.events[1]
    assert first["receipt_id"] == "op" and first["session_id"] == "main" and first["request_id"] is None
    assert {"status_code", "control_state", "ok", "delivery_status"}.isdisjoint(first)
    raw = json.loads((player.recorder.root / "raw.jsonl").read_text().splitlines()[1])
    assert raw["source"] == "client_response" and raw["payload"] == {"status": 202, "body": pending}
    ack, session, frozen = player.requests["req"]["stop"]
    assert ack == delivered and frozen == player.fence(row)
    if fault == "deadline":
        player.bounds["condition_seconds"] = 0.025
        with pytest.raises(AssertionError, match="observable condition deadline expired"):
            player._wait_stop(ack, "req", session, exit_required=True)
        assert len(routes) > 3 and set(routes[1:]) == {"/control-status/op"}
        return
    if fault and not (untrusted or unbound_prepared or fault in {"unbound_pending", "bound_pending_not_delivered"}):
        with pytest.raises(AssertionError):
            player._wait_stop(ack, "req", session, exit_required=True)
    else:
        assert player._wait_stop(ack, "req", session, exit_required=True) == complete
    assert routes == [*acknowledgement_routes, "/control-status/op"]
