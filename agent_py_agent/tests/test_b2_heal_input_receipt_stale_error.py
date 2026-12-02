"""B2 heal：终态未知输入回执上残留的旧对账错误只收口一次，不再每轮重读成新失败。"""
from __future__ import annotations

import logging

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings.config import AgentConfig

_REQUEST_ID = "gwreq-msg-b2-heal"
# 3db9d1300 写出的对账错误形状：只有 error_type/category/context/message，没有 reason_code/field。
_LEGACY_LOCKED_ERROR = {"error_type": "OperationalError", "category": "io",
                        "context": "gateway.input_receipt.reconcile", "message": "database is locked",
                        "retryable": True}


# 函数用途: 清空进程内回执缓存，让每个用例像一次新启动。
def _clear_caches() -> None:
    with delivery._ReceiptFailureCache.lock:
        delivery._ReceiptFailureCache.entries.clear()
    with delivery._CONSUMED_RECEIPT_STAMP_LOCK:
        delivery._CONSUMED_RECEIPT_STAMP_CACHE.clear()
    with delivery._RECEIPT_DIR_CACHE_LOCK:
        delivery._RECEIPT_DIR_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolated_caches():
    _clear_caches()
    yield
    _clear_caches()


# 函数用途: 建一个 echo 后端的 Gateway 宿主与其目录。
def _gateway(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), prompt_files=[],
                                    gateway_per_user_owner_scoping=False), tmp_path / "ws")
    agent.backend = get_backend("echo", agent.config)
    paths = gateway_paths(agent)
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    return agent, paths


# 函数用途: 写一条没有 guidance 绑定的终态未知回执，可带旧版残留错误，并可把原请求归档成终态。
def _seed(paths, *, reconcile_error, archived=True):
    prepared = {"id": _REQUEST_ID, "request_id": _REQUEST_ID, "kind": "ask", "goal": "old input",
                "user_id": "local-agent", "metadata": {"client_input_digest": "digest-b2-heal"}}
    row = delivery.GatewayInputReceipt(_REQUEST_ID, "digest-b2-heal", "msg-b2-heal", "terminal_unknown", prepared,
                                       delivery._prepared_payload_digest(prepared), "guidance-retired",
                                       target_turn_id="turn-retired", updated_at=100.0,
                                       reconcile_error=dict(reconcile_error))
    path = delivery.gateway_input_receipt_path(paths, _REQUEST_ID)
    write_json_file_atomic(path, row.to_dict())
    if archived:
        write_json_file_atomic(paths.terminal / f"{_REQUEST_ID}.json", {
            "schema_version": "gateway_terminal_request.v1", "id": _REQUEST_ID,
            "terminal_response": {"id": _REQUEST_ID, "status": "done"}})
    return path


# 函数用途: 跑若干轮对账（每两轮清一次进程缓存模拟重启），返回未收口异常次数与回执文件写入次数。
def _cycles(paths, agent, path, count=6):
    raised = writes = 0
    before = path.stat().st_mtime_ns
    for cycle in range(count):
        if cycle and cycle % 2 == 0:
            _clear_caches()
        summary = delivery.reconcile_gateway_input_receipts(paths, agent)
        try:
            delivery.raise_if_input_reconcile_unsettled(summary)
        except delivery.GatewayInputReconcileUnsettledError:
            raised += 1
        current = path.stat().st_mtime_ns
        writes += current != before
        before = current
    return raised, writes


@pytest.mark.parametrize("archived", [True, False])
def test_stale_legacy_reconcile_error_settles_once(tmp_path, caplog, archived):
    agent, paths = _gateway(tmp_path)
    path = _seed(paths, reconcile_error=_LEGACY_LOCKED_ERROR, archived=archived)
    with caplog.at_level(logging.INFO, logger=delivery.__name__):
        raised, writes = _cycles(paths, agent, path)
    # 旧代码：每轮都把残留错误重读成新失败（6/6），回执从不改写。
    assert raised == 0
    assert writes == 1
    receipt = delivery.read_gateway_input_receipt(paths, _REQUEST_ID)
    assert receipt is not None and receipt.state == "terminal_unknown" and receipt.reconcile_error == {}
    settled = [row for row in caplog.records if "GATEWAY_INPUT_RECEIPT_STALE_ERROR_SETTLED" in row.getMessage()]
    assert len(settled) == 1
    message = settled[0].getMessage()
    assert f"request_id={_REQUEST_ID}" in message and "error_type=OperationalError" in message


def test_clean_terminal_unknown_receipt_is_untouched(tmp_path, caplog):
    agent, paths = _gateway(tmp_path)
    path = _seed(paths, reconcile_error={})
    original = path.read_bytes()
    with caplog.at_level(logging.INFO, logger=delivery.__name__):
        raised, writes = _cycles(paths, agent, path)
    assert (raised, writes) == (0, 0)
    assert path.read_bytes() == original
    assert not [row for row in caplog.records if "STALE_ERROR_SETTLED" in row.getMessage()]


def test_live_reconcile_failure_still_reported_every_cycle(tmp_path, monkeypatch):
    agent, paths = _gateway(tmp_path)
    path = _seed(paths, reconcile_error=_LEGACY_LOCKED_ERROR)

    def _ledger_unreadable(receipt, store):
        raise OSError("guidance ledger unreadable")

    monkeypatch.setattr(delivery, "gateway_input_guidance_binding", _ledger_unreadable)
    raised, _writes = _cycles(paths, agent, path, count=4)
    # 本轮真实失败（非确定性 IO）仍按原 fail-closed 语义每轮上报，不被当成残留错误清掉。
    assert raised == 4
    receipt = delivery.read_gateway_input_receipt(paths, _REQUEST_ID)
    assert receipt.reconcile_error.get("error_type") == "OSError"
