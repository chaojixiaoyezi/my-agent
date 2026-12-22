"""网关突然没了（kill -9、总线错误、断电）以后，重启的进程自己把留下的事收好。"""
import time

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.tests.test_b3_closeout_gateway_budget import (
    _claim,
    _earlier_wait,
    _recover_page,
    paths,  # noqa: F401 - 共用的空网关目录夹具
)
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth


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
