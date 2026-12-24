"""索引先提交，热回执仍是旧前像；第二次收尾有自己的 updated_at，不可覆盖首次结算。"""
from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _submission, _sweep

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/fixture"], ids=["local", "feishu"])
@pytest.mark.parametrize("fallback", ["current", "prior"])
def test_replayed_fallback_keeps_original_commit_time_and_reports_repair_once(
    tmp_path, owner, fallback, monkeypatch, caplog,
):
    paths = gateway_paths_from_root(tmp_path / "owners" / owner / "workspace/runtime/services/gateway")
    ensure_gateway_folders(paths)
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    period, maximum = segments.gateway_terminal_packing_policy(paths)
    key = "replayed"
    request = _submission(paths, key)
    receipt = delivery.GatewayInputReceipt(
        key, delivery._prepared_request_digest(request), key, "consumed", request,
        delivery._prepared_payload_digest(request), key, target_turn_id=key, updated_at=time.time() - 5,
    )
    hot = delivery.gateway_input_receipt_path(paths, key)
    pending = replace(receipt, state="active_pending").to_dict()
    io.write_json_file_atomic(hot, pending)

    def interrupted(*_args):
        raise OSError("模拟确认中断")

    with io.gateway_turn_transition(paths, key), monkeypatch.context() as patch:
        patch.setattr(segments, "_confirm_frame", interrupted)
        with pytest.raises(OSError, match="模拟确认中断"):
            segments.write_consumed_gateway_input_locked(paths, receipt, period=period, max_bytes=maximum)
        assert io.read_json_file(hot) == pending
        sealed = segments.lookup_gateway_terminal_segment(paths, "input_receipts", hot.name)
        assert json.loads(sealed) == receipt.to_dict()
        # 恢复链重新计算 updated_at；已提交的原时间不能被这次重试代替。
        retried = replace(receipt, updated_at=time.time())
        if fallback == "current":
            delivery._commit_consumed_input_locked(paths, retried)
            assert hot.read_bytes() == sealed
        else:
            payload = {**retried.to_dict(), "terminal_segment_generation": receipt.prepared_payload_digest}
            io.write_json_file_atomic(hot, payload)

    def retired():
        return [row.message for row in caplog.records if "GATEWAY_TERMINAL_INPUT_RETIRED" in row.message]

    observed = segments.compact_legacy_gateway_terminal_slice(
        paths, max_ms=5000, unlink_grace_seconds=0, allow_unlink=False,
    )
    assert not observed["errors"] and hot.exists() and not retired()
    assert _sweep(paths)["unlinked"] == 1 and not hot.exists()
    assert _sweep(paths)["unlinked"] == 0
    assert delivery.read_gateway_input_receipt(paths, key) == receipt
    assert segments.lookup_gateway_terminal_segment(paths, "input_receipts", hot.name) == sealed
    expected = ["GATEWAY_TERMINAL_INPUT_RETIRED reason=published_fallback_replay"] if fallback == "prior" else []
    assert retired() == expected
    restored = [row.message for row in caplog.records if "GATEWAY_TERMINAL_INPUT_RESTORED" in row.message]
    expected = ["GATEWAY_TERMINAL_INPUT_RESTORED reason=published_fallback_replay"] if fallback == "current" else []
    assert restored == expected
