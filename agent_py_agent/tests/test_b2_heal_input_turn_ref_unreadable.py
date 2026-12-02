"""B2 heal：回合引用指向读不出的回执（3db9d1300 v3、坏引用）时按“未知只保留”记带登记码的条目，不中止整片维护。"""
from __future__ import annotations

import hashlib
import os
import time

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.input_turn_retention import retire_turn_refs_slice
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.storage_lanes import validate_lane_receipt


# 函数用途: 写一条已消费回执、它的回合引用（锁已过期）与原请求终态；legacy 时把回执改成 3db9d1300 的 v3 形状。
def _seed(paths, request, *, legacy=False):
    turn = "turn-" + request
    old = time.time() - 10 * 86400
    prepared = {"id": request, "kind": "ask", "goal": "old input", "metadata": {"client_input_digest": "digest-" + request}}
    receipt = delivery.GatewayInputReceipt(
        request_id=request, client_input_digest=delivery._prepared_request_digest(prepared),
        client_message_id=request, state="consumed", prepared_request=prepared,
        prepared_payload_digest=delivery._prepared_payload_digest(prepared), guidance_dedupe_key=request,
        target_turn_id=turn, updated_at=old)
    receipt_path = delivery.gateway_input_receipt_path(paths, request)
    write_json_file_atomic(receipt_path, receipt.to_dict())
    delivery._write_active_turn_ref(paths, receipt)
    if legacy:
        payload = receipt.to_dict()
        payload["schema_version"] = "gateway_input_receipt.v3"
        payload["transport"] = {
            "schema_version": "gateway_input_transport.v1", "target": {"kind": "request", "turn_id": turn},
            "gateway_claim": {"request_id": turn, "execution_attempt_id": "gexec-1", "lease_epoch": 1,
                              "lease_owner": "gateway-1"},
            "route": {"c_run_id": "crun-1", "worker": "C"}}
        write_json_file_atomic(receipt_path, payload)
    ref = (paths.root / "input_receipts/by_turn" / hashlib.sha256(turn.encode()).hexdigest()
           / (hashlib.sha256(request.encode()).hexdigest() + ".json"))
    os.utime(str(ref) + ".lock", (1, 1))
    write_json_file_atomic(paths.terminal / (turn + ".json"), {
        "schema_version": "gateway_terminal_request.v1", "id": turn, "turn_phase": "closed", "status": "done",
        "completed_at": old})
    return ref, receipt_path


# 函数用途: 按维护车道的方式反复切片直到走完指定轮数，每片回执都按车道合同校验，返回全部条目错误。
def _passes(paths, count):
    errors, finished = [], 0
    for _ in range(100):
        result = retire_turn_refs_slice(paths, before=time.time() - 7 * 86400, max_entries=3, max_ms=1000)
        validate_lane_receipt({"cursor": {}, "complete": result["complete"], "items": result["scanned_entries"],
                               "bytes": result["bytes"], "errors": result["errors"]})
        errors.extend(result["errors"])
        if result["complete"]:
            finished += 1
            if finished == count:
                return errors
    raise AssertionError("scan did not finish")


def test_legacy_v3_receipt_ref_is_kept_and_reported_without_aborting_the_slice(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    valid_ref, _valid_receipt = _seed(paths, "input-valid")
    legacy_ref, legacy_receipt = _seed(paths, "input-legacy", legacy=True)
    ref_bytes, receipt_bytes = legacy_ref.read_bytes(), legacy_receipt.read_bytes()
    # 旧代码：DataCorruptionError 逃出整片，每轮目录都在同一条坏账处中止维护。
    errors = _passes(paths, 2)
    assert not valid_ref.exists()
    assert legacy_ref.read_bytes() == ref_bytes and legacy_receipt.read_bytes() == receipt_bytes
    assert [(row["code"], row["error_type"]) for row in errors] == [
        ("INPUT_RECEIPT_SCHEMA_UNSUPPORTED", "DataCorruptionError")] * 2


def test_malformed_ref_item_error_is_a_valid_lane_receipt_entry(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ref, _receipt = _seed(paths, "input-torn")
    ref.write_text("{torn", encoding="utf-8")
    # 旧代码：条目只有 name/error_type，没有 code，整条车道回执被 validate_lane_receipt 拒绝。
    errors = _passes(paths, 1)
    assert [(row["code"], row["error_type"]) for row in errors] == [("INPUT_RECEIPT_UNCLASSIFIED", "JSONDecodeError")]
    assert ref.read_text(encoding="utf-8") == "{torn"
