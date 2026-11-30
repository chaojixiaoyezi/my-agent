"""S1 门（独立评审 P1-1/P1-2）：停止义务的失败有界、缺失的义务自愈、期限后 GET 只读投影结论。"""
from __future__ import annotations

import errno
import json
import time

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import io, stop_convergence
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.stop_convergence import STOP_PROOF_NAMES
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _hold_queued_settlement,
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _settled,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


class _Clock:
    """只替换停止义务账的墙钟，其余 time 函数照常。"""

    def __init__(self):
        self.now = time.time()

    def __getattr__(self, name):
        return getattr(time, name)

    def time(self):
        return self.now


def _counts():
    return stop_convergence.stop_watermark()["counts"]


def _side_effect_lines(capsys, operation, operation_id):
    lines = []
    for line in capsys.readouterr().err.splitlines():
        if line.startswith("[gateway-side-effect-error] "):
            report = json.loads(line.removeprefix("[gateway-side-effect-error] "))
            if report.get("operation") == operation and report.get("request_id") == operation_id:
                lines.append(report)
    return lines


def _pending_stop(gateway, monkeypatch, request_id, message_id):
    path = _queued(gateway, _thread(gateway), request_id)
    release = _hold_queued_settlement(monkeypatch)
    code, body = _stop(gateway, message_id)
    assert code == 202 and body["control_state"] == "stop_convergence_pending", body
    return path, release, body["operation_id"]


def test_stop_maintenance_page_shares_one_budget_after_side_effects(gateway, monkeypatch):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(clock, "monotonic", lambda: clock.now)
    monkeypatch.setattr(io, "time", clock)
    operation_ids = [f"gwctl-msg-{number:032x}" for number in range(3)]
    for operation_id in operation_ids:
        stop_convergence.note_stop_obligation(paths, operation_id)

    attempts = []

    def advance(_agent, _paths, operation_id):
        current = io.gateway_request_remaining_seconds()
        io._mark_gateway_request_started()
        assert io.gateway_request_remaining_seconds() == current
        attempts.append((operation_id, current))
        clock.now += operations._STOP_LANE_STEP_SECONDS * 0.6
        return True

    monkeypatch.setattr(operations, "_advance_stop_obligation", advance)
    assert operations.drain_stop_obligations(agent, paths) == 0.0
    assert [operation_id for operation_id, _ in attempts] == operation_ids[:2]
    assert 0 < attempts[1][1] < attempts[0][1]
    assert _obligations(gateway) == [operation_ids[2]]
    assert operations.drain_stop_obligations(agent, paths) is None
    assert attempts[-1][0] == operation_ids[2]


def _fail_first_obligation_write(monkeypatch):
    original, calls = stop_convergence.write_private_json_file_atomic_unlocked, []

    def write(path, payload, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("controlled obligation write failure")
        return original(path, payload, *args, **kwargs)

    monkeypatch.setattr(stop_convergence, "write_private_json_file_atomic_unlocked", write)


def test_unreadable_receipt_retries_quietly_then_abandons_after_the_deadline(gateway, monkeypatch, capsys):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    # 水位跨本进程全部 Gateway 根；先登记本根的空账，再精确核对本次增减。
    assert stop_convergence.due_stop_obligations(paths) == ([], None)
    previous_open = stop_convergence.stop_watermark()["open_obligations"]
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-corrupt", "stop-corrupt")
    _receipt_path(gateway, operation_id).write_bytes(b"{not json")
    capsys.readouterr()
    abandoned = _counts().get("obligation_abandoned", 0)
    # 期限内：读失败（也可能是 EMFILE 一类瞬时错误）照常按退避重试，不放弃，连续失败只报首次。
    for _ in range(8):
        clock.now += 3.0
        operations.drain_stop_obligations(agent, paths)
    assert _obligations(gateway) == [operation_id]
    assert len(_side_effect_lines(capsys, "drain_stop_obligation", operation_id)) == 1
    assert stop_convergence.stop_watermark()["open_obligations"] == previous_open + 1
    # 期限过后：连续失败已到上限，放弃该义务并报一次；不再以 2 s 节拍永久重试。
    clock.now += stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS
    operations.drain_stop_obligations(agent, paths)
    assert _obligations(gateway) == []
    assert len(_side_effect_lines(capsys, "abandon_stop_obligation", operation_id)) == 1
    assert _counts().get("obligation_abandoned", 0) == abandoned + 1
    assert stop_convergence.due_stop_obligations(paths) == ([], None)
    assert stop_convergence.stop_watermark()["open_obligations"] == previous_open
    # 读不出的回执不能被保留扫描当作进行中 stop 补登记。
    operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=7)
    assert _obligations(gateway) == []


def test_proof_failure_after_the_deadline_still_settles_the_receipt(gateway, monkeypatch):
    agent, paths, _ = gateway
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-proofs", "stop-proofs")

    def broken(*_args):
        raise RuntimeError("controlled proof source failure")

    monkeypatch.setattr(stop_convergence, "evaluate_stop_proofs", broken)
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    unavailable = _counts().get("proofs_unavailable", 0)
    operations.drain_stop_obligations(agent, paths)
    receipt = json.loads(_receipt_path(gateway, operation_id).read_bytes())
    assert receipt["state"] == "physical_exit_unconfirmed"
    assert receipt["result"]["details"]["convergence"]["pending"] == [
        {"kind": "request", "id": "q-proofs", "missing": list(STOP_PROOF_NAMES)}]
    assert _obligations(gateway) == [] and _counts().get("proofs_unavailable", 0) == unavailable + 1


def test_missing_obligation_is_restored_by_get_without_rewriting_the_receipt(gateway, monkeypatch):
    agent, paths, _ = gateway
    _fail_first_obligation_write(monkeypatch)
    path, release, operation_id = _pending_stop(gateway, monkeypatch, "q-restore", "stop-restore")
    assert _obligations(gateway) == []
    before = _receipt_path(gateway, operation_id).read_bytes()
    restored = _counts().get("obligation_restored", 0)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "stop_convergence_pending"
    assert _receipt_path(gateway, operation_id).read_bytes() == before
    assert _obligations(gateway) == [operation_id] and _counts().get("obligation_restored", 0) == restored + 1
    # 已有义务时 GET 只做一次 stat，不重复登记。
    _request(gateway, "GET", f"/control-status/{operation_id}")
    assert _counts().get("obligation_restored", 0) == restored + 1
    release()
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "completed"
    assert _settled(gateway, path) and _obligations(gateway) == []


def test_past_deadline_get_projects_a_conclusion_and_the_lane_persists_it(gateway, monkeypatch):
    agent, paths, _ = gateway
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    _fail_first_obligation_write(monkeypatch)
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-late", "stop-late")
    before = _receipt_path(gateway, operation_id).read_bytes()
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
    assert polled["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED"
    # 投影只读：回执字节不变；义务已补登记，车道随后把同一结论写成持久状态。
    assert _receipt_path(gateway, operation_id).read_bytes() == before
    assert _obligations(gateway) == [operation_id]
    operations.drain_stop_obligations(agent, paths)
    assert json.loads(_receipt_path(gateway, operation_id).read_bytes())["state"] == "physical_exit_unconfirmed"
    assert _obligations(gateway) == []


def test_crashed_first_stop_without_obligation_is_restored_by_the_retention_scan(gateway, monkeypatch):
    agent, paths, _ = gateway
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-crash", "stop-crash")
    # 模拟首次受理在写下 executing 回执之后、登记停止义务之前崩溃：acted 未知，义务文件不存在。
    receipt_path = _receipt_path(gateway, operation_id)
    payload = json.loads(receipt_path.read_bytes())
    payload.update(state="executing", result={}, error={})
    payload["stop_manifest"]["acted"] = None
    write_json_file_atomic(receipt_path, payload)
    stop_convergence.settle_stop_obligation(paths, operation_id)
    result = operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=7)
    assert result["kept_nonterminal"] >= 1 and _obligations(gateway) == [operation_id]
    before = receipt_path.read_bytes()
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
    assert polled["details"]["convergence"]["manifest_complete"] is False
    assert receipt_path.read_bytes() == before
    operations.drain_stop_obligations(agent, paths)
    assert json.loads(receipt_path.read_bytes())["state"] == "physical_exit_unconfirmed"
    assert _obligations(gateway) == []


def _fail_receipt_writes(monkeypatch):
    """推进回执的写入一直失败（如 ENOSPC）：回执本身仍可读、仍停在进行中。"""

    def write(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "controlled persistent receipt write failure")

    original = operations._stop_receipt_write
    monkeypatch.setattr(operations, "_stop_receipt_write", write)
    return lambda: monkeypatch.setattr(operations, "_stop_receipt_write", original)


def test_abandoned_obligation_of_a_readable_receipt_is_never_resurrected(gateway, monkeypatch, capsys):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-stuck", "stop-stuck")
    restore_writes = _fail_receipt_writes(monkeypatch)
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    capsys.readouterr()
    abandoned, restored = _counts().get("obligation_abandoned", 0), _counts().get("obligation_restored", 0)
    for _ in range(stop_convergence._STOP_OBLIGATION_FAILURE_LIMIT_COUNT):
        clock.now += 3.0
        operations.drain_stop_obligations(agent, paths)
    assert _obligations(gateway) == [] and _counts().get("obligation_abandoned", 0) == abandoned + 1
    assert json.loads(_receipt_path(gateway, operation_id).read_bytes())["state"] == "stop_convergence_pending"
    # 回执仍可读、仍进行中：保留扫描与 GET 反复走过它，也不再补登记、不再起一轮放弃。
    for _ in range(3):
        result = operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=7)
        assert result["kept_nonterminal"] >= 1
        code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
        assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
        clock.now += 3.0
        operations.drain_stop_obligations(agent, paths)
    assert _counts().get("obligation_restored", 0) == restored and _obligations(gateway) == []
    assert stop_convergence.due_stop_obligations(paths) == ([], None)
    assert _counts().get("obligation_abandoned", 0) == abandoned + 1
    assert len(_side_effect_lines(capsys, "abandon_stop_obligation", operation_id)) == 1
    # 同 ID 重试直接推进回执、不经停止义务：故障消除后照常收口，不需要清除放弃记录。
    restore_writes()
    code, retried = _stop(gateway, "stop-stuck")
    assert code == 202 and retried["control_state"] == "physical_exit_unconfirmed", retried
    assert json.loads(_receipt_path(gateway, operation_id).read_bytes())["state"] == "physical_exit_unconfirmed"
    assert _obligations(gateway) == []


def test_restored_obligation_keeps_the_receipt_deadline(gateway, monkeypatch):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-old", "stop-old")
    receipt_path = _receipt_path(gateway, operation_id)
    payload = json.loads(receipt_path.read_bytes())
    frozen_at = time.time() - 3 * stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS
    payload["stop_manifest"]["frozen_at"] = frozen_at
    write_json_file_atomic(receipt_path, payload)
    # 义务确实丢失（例如登记时达上限），本进程的收敛车道索引已建立。
    stop_convergence.settle_stop_obligation(paths, operation_id)
    assert stop_convergence.due_stop_obligations(paths) == ([], None)
    restored = _counts().get("obligation_restored", 0)
    operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=7)
    assert _obligations(gateway) == [operation_id] and _counts().get("obligation_restored", 0) == restored + 1
    stored = json.loads((paths.root / "stop_obligations" / f"{operation_id}.json").read_text(encoding="utf-8"))
    index = stop_convergence._INDEXES[stop_convergence._root_key(paths)]
    assert stored["noted_at"] == frozen_at and index.records[operation_id]["noted_at"] == frozen_at
    # 期限从冻结时刻算早已过去：连续失败到上限即放弃，不再白等一个 120 s。
    _fail_receipt_writes(monkeypatch)
    abandoned = _counts().get("obligation_abandoned", 0)
    for _ in range(stop_convergence._STOP_OBLIGATION_FAILURE_LIMIT_COUNT):
        clock.now += 3.0
        operations.drain_stop_obligations(agent, paths)
    assert _obligations(gateway) == [] and _counts().get("obligation_abandoned", 0) == abandoned + 1
    assert clock.now - time.time() < stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS


def test_past_deadline_projection_of_an_unexecuted_stop_carries_the_full_result(gateway, monkeypatch):
    _path, _release, operation_id = _pending_stop(gateway, monkeypatch, "q-schema", "stop-schema")
    receipt_path = _receipt_path(gateway, operation_id)
    payload = json.loads(receipt_path.read_bytes())
    payload.update(state="executing", result={}, error={})
    payload["stop_manifest"]["acted"] = None
    write_json_file_atomic(receipt_path, payload)
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
    # 与旧回执未确认的投影同形：kind/ok/request_id/投递状态俱全，文案与错误码照常。
    assert polled["kind"] == "stop" and polled["ok"] is False and polled["delivery_status"] == "unknown"
    assert polled["request_id"] == payload["expected_turn_id"]
    assert polled["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED" and "无法确认" in polled["message"]
