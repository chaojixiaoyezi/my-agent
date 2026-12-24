"""固定时间片内推进原终态投影与启动收尾责任。"""

import errno
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.gateway_parts import durable_commit, io, recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.terminal_closeout_due import due_terminal_closeouts
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayStartupRecovery
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth


@pytest.fixture
def paths(tmp_path):
    with kept_files.writable_process_scope(False):
        result = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(result)
        yield result


def _claim(paths, request_id):
    pending = io.write_gateway_request(paths, {"id": request_id, "kind": "ask", "prompt": "验收原请求"})
    claim = claim_request(paths, pending)
    assert claim is not None
    return claim


def _terminalize(paths, claim, *, ok, error_code=""):
    response = {"id": claim.request_id, "ok": ok, "status": "done" if ok else "failed", "error_code": error_code}
    return recovery.terminalize_gateway_request_file(
        paths, claim.path, paths.done if ok else paths.failed, claim.request_id, terminal_response=response,
    )


@pytest.mark.parametrize(("real_clock", "slow_success", "resume_limit"), [
    (False, False, False), (False, True, False), (True, False, False), (False, True, True),
], ids=("controlled", "completed-slow-phase", "real-25ms", "completed-resume-limit"))
def test_slow_terminal_leaves_exact_pending_version_and_healthy_successor_projects(
    paths, monkeypatch, real_clock, slow_success, resume_limit,
):
    first = _terminalize(
        paths, _claim(paths, "a-slow"), ok=not resume_limit,
        error_code=recovery.TURN_RESUME_LIMIT_ERROR_CODE if resume_limit else "",
    )
    first_projection = (paths.failed if resume_limit else paths.done) / first.name
    successor = _terminalize(paths, _claim(paths, "b-healthy"), ok=True)
    canonical_bytes = [path.read_bytes() for path in (first, successor)]
    first_projection.unlink()
    if real_clock:
        # 正常等到确认的真投影后继，用真实短片核文件和索引 CAS。
        recovery._project_recovered_terminal_response(paths, successor.stem, True)
    else:
        (paths.done / successor.name).unlink()
    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    [first_version, _] = index.page("terminal")
    calls = []
    blocked = True
    clock = [time.monotonic()]
    if not real_clock:
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    original_settle = recovery._settle_turn_guidance

    def settle(store, request_id, response):
        calls.append(request_id)
        summary = original_settle(store, request_id, response)
        if request_id == first.stem and blocked:
            if real_clock:
                time.sleep(0.030)
            else:
                clock[0] += 0.030
            if not slow_success:
                raise BlockingIOError(errno.EAGAIN, "受控原插话结算超时")
        return summary

    end_checks = []
    dead_checks = []

    def reject_pending(request_id, **_):
        end_checks.append(request_id)
        return {}

    guidance = SimpleNamespace(recovery=SimpleNamespace(
        reject_pending=reject_pending,
        settle_dead_turn=lambda request_id, **_: dead_checks.append(request_id) or {},
        closeout_replay_receipts=lambda _: [],
    ))
    store = SimpleNamespace(guidance=guidance)
    monkeypatch.setattr(recovery, "_recovery_conversation_store", lambda *_: store)
    monkeypatch.setattr(recovery, "_settle_turn_guidance", settle)
    side_effect_errors = []
    monkeypatch.setattr(recovery, "_report_gateway_side_effect_error", lambda *args: side_effect_errors.append(args))

    for _ in range(30 if real_clock else 1):
        projected, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, limit=2, slice_ms=25)
        assert projected == 0 and not errors
        if calls:
            break
    assert calls == [first.stem]
    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    if not real_clock:
        assert io.read_json_snapshot(cursor).payload["last_name"] == first.name
    assert index.page("terminal")[0] == first_version
    for _ in range(30 if real_clock else 1):
        projected, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, limit=1, slice_ms=25)
        assert not errors
        if all(key != successor.stem for key, _ in index.page("terminal")):
            break
        if real_clock:
            time.sleep(0.27)
    assert all(key != successor.stem for key, _ in index.page("terminal"))
    assert (paths.done / successor.name).exists() and not first_projection.exists()
    if not real_clock:
        assert successor.stem in calls and calls.count(first.stem) == 1
    assert first_version in index.page("terminal")
    assert not side_effect_errors
    assert [path.read_bytes() for path in (first, successor)] == canonical_bytes
    assert list(paths.inbox.glob("*.json")) == list(paths.processing.glob("*.json")) == []

    if real_clock:
        # 真实墙钟核仍被阻断时健康后继的前进；回绕与第二次退避使用确定性时钟。
        return
    assert io.read_json_snapshot(cursor).payload["last_name"] == successor.name
    if not slow_success:
        # 游标已在后继。仍在退避中的首键被回绕访问，但不再次执行结算。
        retry = recovery._TERMINAL_RETRY[first]
        assert retry[0] == first_version[1] and retry[1] == 1
        assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=2, slice_ms=25) == (0, [])
        assert io.read_json_snapshot(cursor).payload["last_name"] == successor.name
        assert recovery._TERMINAL_VISIT_PROGRESS[cursor][1] == first.name
        assert recovery._TERMINAL_RETRY[first] == retry and calls.count(first.stem) == 1
        clock[0] = retry[2] + 0.001
        assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=2, slice_ms=25) == (0, [])
        version, attempt, next_retry = recovery._TERMINAL_RETRY[first]
        assert version == first_version[1] and attempt == 2 and calls.count(first.stem) == 2
        assert next_retry - clock[0] == pytest.approx(0.5)
        assert index.page("terminal") == (first_version,)
        clock[0] = next_retry + 0.001
    else:
        clock[0] += 0.27
    blocked = slow_success
    # 最后一拍仍限时；其余展示分步有界补交。
    _, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, limit=2, slice_ms=25)
    assert not errors and not index.page("terminal")
    if slow_success:
        assert calls.count(first.stem) == 1
    else:
        assert calls.count(first.stem) >= 2
    assert first.stem in end_checks
    if resume_limit:
        assert dead_checks == [first.stem]
    assert [path.read_bytes() for path in (first, successor)] == canonical_bytes
    assert list(paths.inbox.glob("*.json")) == list(paths.processing.glob("*.json")) == []


class _StageClock:
    """被测阶段之前停着，进入之后按真实时间走：机器再慢也走得到那一步，那之后的 25 毫秒片限仍是真的。"""

    def __init__(self):
        self._real = time.monotonic
        self._now, self._since = self._real(), None

    def monotonic(self):
        return self._now if self._since is None else self._now + self._real() - self._since

    def run(self):
        self._since = self._real()

    def stop(self):
        self._now, self._since = self.monotonic(), None


@pytest.mark.parametrize("stage", ("refresh", "known-key-audit"))
@pytest.mark.parametrize("real_clock", (False, True), ids=("controlled", "real-25ms"))
def test_terminal_dispatcher_acknowledges_recorded_rows_before_slow_discovery(
    paths, monkeypatch, stage, real_clock,
):
    stable = _terminalize(paths, _claim(paths, "a-known"), ok=True)
    recovery._project_recovered_terminal_response(paths, stable.stem, True)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None) == (0, [])
    index = RecoveryPendingIndex(paths.root)
    assert not index.page("terminal")
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25))
    dispatcher._terminal_projection_startup = True
    clock, stage_clock = [time.monotonic()], _StageClock()
    monkeypatch.setattr(time, "monotonic", stage_clock.monotonic if real_clock else lambda: clock[0])

    original_refresh = RecoveryPendingIndex.refresh
    original_audit = recovery._terminal_marker_audit_matches
    delays = []
    inject = True

    def delay():
        started = time.monotonic()
        if real_clock:
            stage_clock.run()
            time.sleep(0.030)
        else:
            clock[0] += 0.030
        delays.append(time.monotonic() - started)

    def refresh(*args, **kwargs):
        result = original_refresh(*args, **kwargs)
        if inject:
            delay()
        return result

    def audit(*args, **kwargs):
        result = original_audit(*args, **kwargs)
        if inject:
            delay()
        return result

    if stage == "refresh":
        monkeypatch.setattr(RecoveryPendingIndex, "refresh", refresh)
    else:
        monkeypatch.setattr(recovery, "_terminal_marker_audit_matches", audit)

    def unexpected_settlement(*_args, **_kwargs):
        pytest.fail("已投影的终态只需按版本确认")

    monkeypatch.setattr(recovery, "_recover_and_release_actor", unexpected_settlement)
    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    initial_scan_at = io.read_json_snapshot(cursor).payload["full_scan_at"]
    ticks = []
    for sequence in range(3):
        # 每拍都有一个排在新待核条目前的已知键，保证原审计实际进入慢点。
        known = _terminalize(paths, _claim(paths, f"r-{sequence}-known"), ok=True)
        recovery._project_recovered_terminal_response(paths, known.stem, True)
        known_version = dict(index.page("terminal"))[known.stem]
        assert recovery._ack_terminal_projection(paths, known, index, known_version)
        item = _terminalize(paths, _claim(paths, f"r-{sequence}-recorded"), ok=True)
        recovery._project_recovered_terminal_response(paths, item.stem, True)
        version = dict(index.page("terminal"))[item.stem]
        dispatcher._project_terminals_once()
        stage_clock.stop()
        visit = io.read_json_snapshot(cursor).payload
        ticks.append((item.stem, version, dict(index.page("terminal")), visit))
    assert len(delays) == 3 and all(delay > 0.025 for delay in delays)
    assert all(key not in pending for key, _version, pending, _visit in ticks), ticks
    assert dispatcher._projection_page_deferred and dispatcher._terminal_projection_startup
    if not real_clock:
        assert all(visit["last_name"] == f"{key}.json" and visit["settlement_pending"]
                   and visit["full_scan_at"] == initial_scan_at for key, _version, _pending, visit in ticks)

    inject = False
    for _ in range(4):
        dispatcher._project_terminals_once()
        if io.read_json_snapshot(cursor).payload["caught_up"]:
            break
    assert not dispatcher._terminal_projection_startup
    assert io.read_json_snapshot(cursor).payload["caught_up"] and not index.page("terminal")


def test_busy_terminal_discovery_keeps_recorded_ack_and_visit(paths, monkeypatch):
    canonical = _terminalize(paths, _claim(paths, "recorded-during-discovery-contention"), ok=True)
    recovery._project_recovered_terminal_response(paths, canonical.stem, True)
    index = RecoveryPendingIndex(paths.root)
    assert index.page("terminal")[0][0] == canonical.stem
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)

    def busy_refresh(index, *_args, **_kwargs):
        assert time.monotonic() < index.deadline
        raise BlockingIOError(errno.EBUSY, "受控发现写锁争用")

    monkeypatch.setattr(RecoveryPendingIndex, "refresh", busy_refresh)
    page = {}
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True, slice_ms=25,
                                                       page_report=page) == (0, [])
    assert page["selected"] == 1 and page["scan_pending"] and page["discovery_pending"]
    assert not page.get("budget_exhausted") and not index.page("terminal")
    cursor = io.read_json_snapshot(paths.root / "projection_state" / "terminal_cursor.json").payload
    assert cursor["last_name"] == canonical.name and cursor["settlement_pending"]
    assert not cursor["caught_up"] and cursor["full_scan_at"] == 0.0


def test_terminal_projection_discovers_legacy_row_after_index_deletion(paths, monkeypatch):
    canonical = _terminalize(paths, _claim(paths, "legacy-terminal"), ok=True)
    recovery._project_recovered_terminal_response(paths, canonical.stem, True)
    index = RecoveryPendingIndex(paths.root)
    assert index.page("terminal")[0][0] == canonical.stem
    discard_budgeted_writer(index.path)
    assert all(not index.path.with_name(index.path.name + suffix).exists() for suffix in ("-wal", "-shm"))
    index.path.unlink()
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    page = {}
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=25, page_report=page) == (0, [])
    assert page["selected"] == 1 and not index.page("terminal")


def test_startup_retries_exact_durability_confirmation_without_repeating_sync(paths, monkeypatch):
    claim = _claim(paths, "published-before-confirmation")
    canonical = paths.terminal / claim.path.name
    marker = durable_commit.terminal_confirmation_path(canonical)
    token_key = durable_commit.TERMINAL_COMMIT_TOKEN
    real_lookup = io.lookup_gateway_receipt_bytes

    def busy_confirmation(path, **kwargs):
        if path == marker:
            raise BlockingIOError(errno.EBUSY, "原确认回执索引忙")
        return real_lookup(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(io, "lookup_gateway_receipt_bytes", busy_confirmation)
        with pytest.raises(BlockingIOError) as error:
            _terminalize(paths, claim, ok=False)
    assert error.value.errno == errno.EBUSY
    assert (error.value.attempt_id, error.value.lease_epoch) == (claim.execution_attempt_id, claim.lease_epoch)
    assert error.value.phase == "confirmation_read"
    assert isinstance(error.value.__cause__, BlockingIOError)
    assert claim.path.exists() and canonical.exists() and not marker.exists()
    original = canonical.read_bytes()
    token = io.read_json_snapshot(canonical).payload[token_key]

    # 新进程没有继承成功同步的内存见证；每次真实成功同步都超过一个片。
    monkeypatch.setattr(recovery, "_TERMINAL_SYNCED", OrderedDict())
    clock = [time.monotonic()]
    wall_clock = [time.time()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "time", lambda: wall_clock[0])
    syncs = []
    sync = durable_commit.reaffirm_durable_commit

    def slow_sync(path, phase):
        sync(path, phase)
        syncs.append((path, phase))
        clock[0] += 0.030

    monkeypatch.setattr(durable_commit, "reaffirm_durable_commit", slow_sync)
    unlink = Path.unlink
    hot_attempts = []

    def interrupted_unlink(path, *args, **kwargs):
        if path == claim.path:
            hot_attempts.append(path)
            if len(hot_attempts) == 1:
                raise OSError(errno.EBUSY, "原热记录暂不能退出")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupted_unlink)
    scan = recovery.ProcessingRecoveryScan()
    startup = GatewayStartupRecovery(scan, pending=True)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(
        retention_scan_slice_ms=25, retention_scan_slice_entries=128, gateway_processing_timeout_seconds=900,
    ))
    dispatcher._processing_recovery_scan = scan
    dispatcher._startup_processing_recovery = startup
    dispatcher._recovery_context = lambda *, startup=False, planned_restart=False: recovery._RecoveryContext(
        time.time(), 2, 1, startup, None, None, planned_restart=planned_restart,
    )
    dispatcher._recover_throttle = gateway_loops._RecoverThrottle(dispatcher.bootstrap_agent)
    diagnostics = []
    monkeypatch.setattr(gateway_loops, "_report_processing_recovery_failures", diagnostics.extend)
    published = []
    startup.ready_callback.set_result(lambda: published.append((marker.exists(), not claim.path.exists())))
    try:
        dispatcher._recover_once()
        assert startup.pending and scan.more and not published and not diagnostics
        assert syncs == [(canonical, "terminal")]
        assert claim.path.exists() and not marker.exists() and startup.failed == 0
        due, _ = due_terminal_closeouts(paths)
        assert [(entry.request_id, entry.attempt_id) for entry in due] == [
            (claim.request_id, claim.execution_attempt_id),
        ]

        delay = dispatcher._drain_deferred_closeouts()
        assert delay is not None and delay > 0
        assert marker.exists() and claim.path.exists() and hot_attempts == [claim.path]
        assert syncs == [(canonical, "terminal")] and not published and not diagnostics
        assert due_terminal_closeouts(paths)[0] == []

        wall_clock[0] += delay
        assert dispatcher._drain_deferred_closeouts() is None
        assert marker.exists() and not claim.path.exists()
        assert hot_attempts == [claim.path, claim.path]
        assert due_terminal_closeouts(paths) == ([], None)
        dispatcher._recover_once()
        assert startup.pending and not scan.more and not published
        dispatcher._recover_once()
        assert not startup.pending and published == [(True, True)] and not diagnostics
    finally:
        scan.close()
    assert syncs == [(canonical, "terminal")]
    assert io.read_json_snapshot(marker).payload[token_key] == token
    assert io.lookup_gateway_receipt_bytes(canonical, no_repair=True) == original
    assert not list(paths.inbox.glob("*.json"))


def test_canonical_permission_fault_is_reported_once_and_keeps_startup_hot_obligation(paths, monkeypatch):
    claim = _claim(paths, "canonical-permission-denied")
    canonical = paths.terminal / claim.path.name
    marker = durable_commit.terminal_confirmation_path(canonical)
    confirm = recovery._confirm_terminal_durability
    lstat = Path.lstat
    denied = True

    def denied_stat(path, *args, **kwargs):
        if path == canonical and denied:
            raise PermissionError(errno.EACCES, "不能核对原终态文件")
        return lstat(path, *args, **kwargs)

    def confirm_during_permission_fault(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", denied_stat)
            confirm(*args, **kwargs)

    monkeypatch.setattr(recovery, "_confirm_terminal_durability", confirm_during_permission_fault)
    with pytest.raises(OSError) as rejected:
        _terminalize(paths, claim, ok=False)
    assert rejected.value.errno == errno.EACCES and not isinstance(rejected.value, BlockingIOError)
    assert claim.path.is_file() and canonical.is_file() and not marker.exists()
    original = canonical.read_bytes()
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    scan = recovery.ProcessingRecoveryScan()
    context = recovery._RecoveryContext(time.time(), 2, 5, True, None, None)
    try:
        report = recovery.recover_gateway_processing_slice(paths, scan, context, limit=128, slice_ms=25)
        [error] = report.load_errors
        assert (error["error_type"], error["errno"], error["phase"]) == ("PermissionError", errno.EACCES, "canonical_read")
        assert error["durability_pending"] and error["terminal_published"]
        assert scan.more and claim.path.is_file() and not marker.exists()
        clock[0] += 5
        repeated = recovery.recover_gateway_processing_slice(paths, scan, context, limit=128, slice_ms=25)
        assert not repeated.load_errors and not repeated.summary["failed"] and scan.more
        assert claim.path.is_file() and not marker.exists()
        denied = False
        clock[0] += 5
        settled = recovery.recover_gateway_processing_slice(paths, scan, context, limit=128, slice_ms=25)
        assert not settled.load_errors and not settled.summary["requeued"] and not scan.more
    finally:
        scan.close()
    assert marker.is_file() and not claim.path.exists()
    assert io.lookup_gateway_receipt_bytes(canonical, no_repair=True) == original
    assert not list(paths.inbox.glob("*.json"))


def test_unreadable_terminal_presence_can_never_requeue_the_original_attempt(paths, monkeypatch):
    claim = _claim(paths, "terminal-presence-denied")
    _, dead = _old_birth(True)
    io.update_json_file_atomic(claim.path, lambda row: dict(row, lease_process_identity=dead))
    hot = io.read_json_snapshot(claim.path).payload
    hot_bytes = claim.path.read_bytes()
    canonical = paths.terminal / claim.path.name
    row = recovery._terminal_gateway_request_payload(
        claim.request_id, hot, {"id": claim.request_id, "ok": True, "status": "done"},
    )
    token = uuid4().hex
    token_key = durable_commit.TERMINAL_COMMIT_TOKEN
    io.write_json_file_atomic(canonical, {**row, token_key: token}, durability="terminal")
    original = canonical.read_bytes()
    marker = durable_commit.terminal_confirmation_path(canonical)
    lstat = Path.lstat
    denied = True

    def deny_terminal_lookup(path, *args, **kwargs):
        if path == canonical and denied:
            raise PermissionError(errno.EACCES, "暂不能判断原规范终态是否已发表")
        return lstat(path, *args, **kwargs)

    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(Path, "lstat", deny_terminal_lookup)
    scan = recovery.ProcessingRecoveryScan()
    context = recovery._RecoveryContext(time.time(), 2, 5, True, None, None)
    try:
        report = recovery.recover_gateway_processing_slice(paths, scan, context, limit=128, slice_ms=25)
        [error] = report.load_errors
        assert (error["errno"], error["phase"], error["terminal_published"]) == (errno.EACCES, "canonical_presence", None)
        assert report.summary["requeued"] == report.summary["failed"] == 0
        assert scan.more and claim.path.read_bytes() == hot_bytes and not list(paths.inbox.glob("*.json"))
        denied = False
        clock[0] += 0.3
        report = recovery.recover_gateway_processing_slice(paths, scan, context, limit=128, slice_ms=25)
        assert report.summary["archived"] == 1 and not scan.more and not report.load_errors
    finally:
        scan.close()
    assert io.read_json_snapshot(marker).payload[token_key] == token and canonical.read_bytes() == original
    assert not claim.path.exists() and not list(paths.inbox.glob("*.json"))
