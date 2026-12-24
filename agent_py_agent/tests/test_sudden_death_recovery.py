"""网关突然没了（kill -9、总线错误、断电）以后，重启的进程自己把留下的事收好。"""
import errno
import time

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts import (
    io,
    queue_service,
    recovery,
    request_ready_index,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import _record_model_wait
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.tests.test_b3_closeout_gateway_budget import (
    _claim,
    _earlier_wait,
    _recover_page,
    paths,  # noqa: F401 - 共用的空网关目录夹具
)
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth
from agent_py_agent.tests.test_w3_bulkhead_effect_and_im_deferral import _seed_runtime_attempt


def _ask(paths, window):  # noqa: F811
    return submit_gateway_ask(paths, params=GatewayAskParams(prompt="合成问题", chat_session_id=window, save=False))[1]


def _recover(paths, *, startup=True):  # noqa: F811
    """恢复车道的若干步：先办到期的延期收尾，再扫一页处理中的请求；不等下一轮全量扫描。"""
    scan = recovery.ProcessingRecoveryScan()
    try:
        for _ in range(12):
            recovery.recover_deferred_terminal_closeouts(
                paths, recovery._RecoveryContext(time.time(), 2, 5, False, None, None))
            if scan.more:
                _recover_page(paths, scan, startup=startup)
    finally:
        scan.close()


@pytest.mark.parametrize("startup", (True, False), ids=("at_start", "while_running"))
@pytest.mark.parametrize("waiting", (False, True), ids=("between_steps", "waiting_for_the_model"))
@pytest.mark.parametrize("busy", (
    BlockingIOError(11, "local IO resource budget expired"),
    ProjectionReadUnavailableError("projection_read_deadline", reason="projection_read_deadline", retryable=True),
), ids=("budget", "archive_index"))
def test_a_stopped_turn_is_published_although_the_archive_index_was_busy_once(paths, monkeypatch, busy, waiting, startup):  # noqa: F811
    _, dead = _old_birth(True)
    claims = [_earlier_wait(paths, dead)[0] if waiting else _claim(paths) for _ in range(2)]
    for claim in claims:
        io.update_json_file_atomic(claim.path, lambda row: dict(
            row, lease_process_identity=dead, lease_started_at=1, lease_heartbeat_at=1, cancel_requested=True,
            cancel_requested_at=time.time()))
    lookup, pending = recovery.gateway_terminal_exists, [busy]

    def busy_once(where, name, **options):
        # 停止结果已经写进处理中的记录，正要发表时封存索引来不及读完。
        if pending and io.read_json_snapshot(where.processing / name).payload.get(
                "schema_version") == "gateway_terminal_request.v1":
            raise pending.pop()
        return lookup(where, name, **options)

    monkeypatch.setattr(recovery, "gateway_terminal_exists", busy_once)
    _recover(paths, startup=startup)
    assert not pending
    for claim in claims:
        assert not claim.path.exists(), "这一轮扫描已经结束，这条停止要等到五分钟后的下一次全量扫描"
        settled = io.read_json_snapshot(paths.terminal / claim.path.name).payload["terminal_response"]
        assert (settled["status"], settled["error_code"]) == ("interrupted", "INTERRUPTED")


@pytest.mark.parametrize("indexed", (True, False), ids=("index_settled", "index_still_empty"))
def test_a_slow_machine_still_starts_every_waiting_request(paths, monkeypatch, indexed):  # noqa: F811
    """重启后机器正忙：每一步都超出派发预算，被打断的请求和新消息也必须能开始，不能一直排队。"""
    _, dead = _old_birth(True)
    interrupted = claim_request(paths, _ask(paths, "win-1"))
    io.update_json_file_atomic(interrupted.path, lambda row: dict(row, lease_process_identity=dead))
    _recover(paths)
    requeued = paths.inbox / interrupted.path.name
    io.update_json_file_atomic(requeued, lambda row: dict(row, not_before_at=time.time() - 1))
    waiting = {requeued.name, *(_ask(paths, f"win-{number}").name for number in range(2, 32))}
    if indexed:
        while request_ready_index.reconcile_ready_slice(paths.inbox):
            pass
    monkeypatch.setattr(request_worker, "GATEWAY_DISPATCH_LOCK_WAIT_SECONDS", 0.0)
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    started = set()
    for _ in range(3 * len(waiting)):
        page, _more, _pins = request_worker._ready_dispatch_page(paths, gate, include_pins=True)
        started.update(request.path.name for request in page)
        if started == waiting:
            break
    assert started == waiting


@pytest.mark.parametrize("read", ("main_agent_run_for_task", "attempt_has_uncertain_operation_effects"))
def test_a_question_cut_off_during_the_model_call_goes_on_although_the_ledger_was_busy_once(tmp_path, monkeypatch, read):
    """12-22 实测：断电后重启，账本正被别的线程打开，这一次没读到就回“无法确认本轮结果，请核对”，其实什么工具都没用过。"""
    agent = _owner_agent(tmp_path, "tui")
    paths = gateway_paths(agent)  # noqa: F811
    ensure_gateway_folders(paths)
    claim = claim_request(paths, _ask(paths, "win-1"))
    _, dead = _old_birth(True)
    io.update_json_file_atomic(claim.path, lambda row: dict(row, lease_process_identity=dead))
    assert _record_model_wait(claim, "cut-off-call", "prepared") == "recorded"
    _seed_runtime_attempt(runtime_db_path(agent.home_paths.owner_home_dir), claim.request_id)
    original, pending = getattr(RuntimeRepository, read), [
        ProjectionReadUnavailableError("snapshot changed", reason="projection_generation_changed", retryable=True)]

    def busy_once(self, *args, **options):
        if pending:
            raise pending.pop()
        return original(self, *args, **options)

    monkeypatch.setattr(RuntimeRepository, read, busy_once)
    context = recovery._RecoveryContext(time.time(), 2, 5, True, agent, None)
    scan, seen = recovery.ProcessingRecoveryScan(), []
    try:
        while scan.more:
            seen.append(recovery.recover_gateway_processing_slice(paths, scan, context, limit=8, slice_ms=1000).summary)
    finally:
        scan.close()
    assert not pending and not (paths.terminal / claim.path.name).exists()
    assert sum(row["requeued"] for row in seen) == 1 and (paths.inbox / claim.path.name).exists()


def test_a_request_goes_back_to_the_queue_even_when_the_disk_is_full(paths, monkeypatch):  # noqa: F811
    """12-22 实测：领取写到一半磁盘满了，退回排队的登记也写不下，四个问题留在处理中没人管，空间恢复后也不动。"""
    waiting, full = _ask(paths, "win-1"), [True]
    body = waiting.read_bytes()

    def until_there_is_space(write):
        def attempt(*args, **options):
            if full:
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(*args, **options)
        return attempt

    from agent_py_agent.agent.user_space import kept_files

    monkeypatch.setattr(queue_service, "write_json_file_atomic", until_there_is_space(queue_service.write_json_file_atomic))
    name = "write_private_json_file_atomic_no_newline_unlocked"
    monkeypatch.setattr(json_io, name, until_there_is_space(getattr(json_io, name)))
    monkeypatch.setattr(kept_files, "move", until_there_is_space(kept_files.move))
    assert claim_request(paths, waiting) is None
    assert waiting.read_bytes() == body and not (paths.processing / waiting.name).exists()
    full.clear()
    while request_ready_index.reconcile_ready_slice(paths.inbox):
        pass
    page, _more, _pins = request_worker._ready_dispatch_page(paths, request_worker.GatewayInboxScanGate(), include_pins=True)
    assert [request.path.name for request in page] == [waiting.name]
    assert claim_request(paths, waiting) is not None
