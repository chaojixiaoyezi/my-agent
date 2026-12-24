"""只用临时回执和函数端口区分已登记的恢复、普通轮审及投递时的 I/O 错误。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.script_effects import (
    allows_external_effects,
    classify_started_failure,
)
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.workflows.script_runner import ScriptRunner


@pytest.mark.parametrize("registered", [True, False])
def test_updated_consumed_receipt_and_new_neighbour_are_both_observed(tmp_path, registered):
    """两个普通键：规范写者下一拍可见；未登记的原地改写在下一次有界审计回绕时可见。"""
    from agent_py_agent.agent.user_space import kept_files

    # 本用例验证旧松散文件布局的 RecoveryPendingIndex 有界审计；kept_files 模式下 consumed 回执 pending_state=0。
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")

        def record(key, updated_at):
            prepared = {"id": key, "kind": "ask", "goal": "ordinary",
                        "metadata": {"client_input_digest": "digest-" + key}}
            return delivery.GatewayInputReceipt(
                key, "digest-" + key, key, "consumed", prepared,
                delivery._prepared_payload_digest(prepared), key, updated_at=updated_at,
            ).to_dict()

        def settle():
            summary = delivery.reconcile_gateway_input_receipts(paths, object())
            assert summary["errors"] == summary["quarantined"] == 0
            return summary["consumed"]

        original = delivery.gateway_input_receipt_path(paths, "earlier")
        write_json_file_atomic(original, record("earlier", 1))
        assert settle() == 1
        assert settle() == 0
        write_json_file_atomic(delivery.gateway_input_receipt_path(paths, "later"), record("later", 2))
        updated = record("earlier", 10000)
        if registered:
            write_json_file_atomic(original, updated)
        else:
            original.write_text(json.dumps(updated), encoding="utf-8")
        first, second = settle(), settle()
        if registered:
            assert first == 2 and second == 0
        else:
            assert first + second == 2
        assert settle() == 0


@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_external_delivery_first_entry_distinguishes_io_from_explicit_refusal(tmp_path, failure):
    """仅调用宿主内存端口；不启动脚本或通道。"""
    calls = []

    def admit(**kwargs):
        calls.append(kwargs["request_key"])
        raise failure("CHANNEL_ADAPTER_UNAVAILABLE: synthetic")

    runner = ScriptRunner(tmp_path, delivery_handler=admit)
    external = {"metadata": {"effects": "external"}}
    assert not allows_external_effects({"metadata": {"effects": "read_only"}})
    assert allows_external_effects(external)
    intent = {"request_key": "first", "message": "sample", "output_refs": []}
    receipts = []
    with pytest.raises(failure) as caught:
        runner._admit_delivery([intent], {}, external, {"run_id": "run"}, receipts=receipts)
    assert calls == ["first"] and not receipts
    uncertain = getattr(caught.value, "delivery_admission_unverified", False)
    assert uncertain is (failure is OSError)
    verdict = classify_started_failure(
        error_code="SCRIPT_RESULT_UNAVAILABLE" if uncertain else "SCRIPT_CONFIGURATION_ERROR",
        exit_code=0, cleanup_failed=False, network_access=True, effects="external",
        delivery_unverified=uncertain,
    )
    assert verdict == (("unknown", "delivery_unverified") if uncertain else ("failed", "process_completed"))
