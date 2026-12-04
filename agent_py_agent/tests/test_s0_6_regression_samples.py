"""S0-6：六个可重放的回归样例（基线录制）。

每个样例断言目标行为。当前代码尚未满足的样例标为 strict xfail（raises=SampleNotYetFixed），并注明由哪一阶段
清除；修好后会 XPASS，strict 让它失败，提醒移除标记。设置 MY_AGENT_S06_BASELINE_DIR 时，每个样例把观测值写成
JSON，作为前后对照的基线。

① 状态页遇到混合目录：非 JSON 杂项文件不应让状态退化为 unknown（S1-1）；别的 owner 的 >128 个真实候选不影响
   本 owner 的精确答案（S5-1），自己的 >128 个候选仍 fail-closed、绝不判空闲。
② stop 同 ID 重试且中间插入 GET：GET 只读，同 ID 重试不得把执行中的 stop 永久写成 terminal_unknown（S1-4）；
   之后才出现的独立任务不被旧 stop 纳入（守护）。
③ local.db 普通车道容量拒绝：工具前的账本求值被拒应分型为 RUNTIME_DB_RECOVERY_DEFERRED / not_started /
   handler_executed=false，而不是 INTERNAL_ERROR（S1-5）。
④ 高编号（≥1024）的健康流不被断开，真正离开的客户端被回收（S0-2 已修，守护）。
⑤ 段尾事件被回滚的封存段：段内仍有存活事件时不得整段删除（S2-1）。
⑥ FIFO 等待者在“唤醒”与“取消判断”不一致时不得越过队头（S1-2）。

①–④ 走真实 Client → Gateway（隔离 HOME、私有端口、回环假模型）；⑤⑥ 是确定性的进程内样例，调用同一生产函数，
因为封存段与线程交错无法经 HTTP 确定性复现。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_text_file_atomic
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.tests.slo.fake_provider import FakeProvider
from agent_py_agent.tests.slo.load import GatewayProcess, json_request, wait_until

pytestmark = pytest.mark.regression

_PARAMS = {"startup_seconds": 60, "probe_seconds": 5, "poll_seconds": 0.05, "teardown_seconds": 20,
           "model_context_window_tokens": 65536}
# 样例 Gateway：单 owner 同时只跑一个回合，便于把后续请求留在 pending；pending 上限放宽到能放下 >128 个候选。
_GATEWAY_CONFIG = {"gateway_user_inflight_limit": 1, "gateway_global_inflight_limit": 64,
                   "gateway_inbox_owner_pending_limit": 256, "gateway_inbox_global_pending_limit": 256}
# 子进程启动前先占住的低编号 FD 数，使之后接受的 socket 编号 ≥1024（样例④）。
_FILLER_FDS = 1100
# 样例里每个可观察条件的等待上限（秒）。
_WAIT = 45.0
# 等待业务流下一帧（空闲心跳 15 秒）的上限（秒）。
_HEARTBEAT_WAIT = 30.0


class SampleNotYetFixed(AssertionError):
    """样例复现了尚未修复的行为；观测值随异常给出。"""


def _baseline(sample: str, observation: dict) -> dict:
    directory = os.environ.get("MY_AGENT_S06_BASELINE_DIR")
    if directory:
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / f"sample-{sample}.json").write_text(
            json.dumps({"sample": sample, "recorded_at": time.time(), **observation}, ensure_ascii=False,
                       indent=1, sort_keys=True))
    return observation


def _require(target_met: bool, observation: dict) -> None:
    if not target_met:
        raise SampleNotYetFixed(json.dumps(observation, ensure_ascii=False, sort_keys=True)[:2000])


class _PromptScript:
    """按当前请求的最后一条用户消息里的标记决定假模型的回答：

    - ``s06-hold=<名字>``：在该名字的阶段释放前挂起回答（同一回合的后续模型调用也经过同一已释放的闸门）；
    - ``s06-tool=<工具>``：返回一次该工具调用（同一回合已有工具结果后改为普通回答）。
    """

    def __init__(self, provider):
        self.provider = provider

    def __len__(self):
        return 1 << 30

    def __getitem__(self, ordinal):
        seen = -1
        for row in list(self.provider.records):
            if not row["is_probe"]:
                seen += 1
                if seen == ordinal:
                    return self._entry(row["body"])
        return {}

    @staticmethod
    def _entry(body):
        messages = body.get("messages", [])
        # 宿主把用户原文放在 "# User Task" 消息里，之后还追加记忆、工作区、运行态等合成用户消息（运行态带会话 ID，
        # 也含 "s06-"）；只认最后一条用户原文消息。
        tasks = [index for index, message in enumerate(messages)
                 if message.get("role") == "user" and str(message.get("content", "")).startswith("# User Task")]
        if not tasks:
            return {}
        position = tasks[-1]
        prompt = str(messages[position].get("content", ""))
        entry = {}
        if hold := re.search(r"s06-hold=([\w-]+)", prompt):
            entry.update(wait_for_release=hold.group(1), deadline_seconds=120)
        tool = re.search(r"s06-tool=([\w-]+)", prompt)
        if tool and not any(message.get("role") == "tool" for message in messages[position + 1:]):
            entry["tool_calls"] = [{"id": f"s06-{tool.group(1)}", "type": "function", "function": {
                "name": tool.group(1), "arguments": json.dumps({"path": ".", "limit": 1})}}]
        return entry


class _SampleGateway(GatewayProcess):
    def _command(self):
        command = super()._command()
        bootstrap = "from agent_py_agent.tests.support.s06_gateway_hooks import main; main()"
        return [command[0], "-c", bootstrap, *command[3:]]


@pytest.fixture(scope="module")
def sample_gateway(tmp_path_factory):
    from agent_py_agent.agent.session_lock.store import SessionLockStore

    root = tmp_path_factory.mktemp("s06")
    control = root / "control"
    control.mkdir()
    patched = {"MY_AGENT_S06_FILLER_FDS": str(_FILLER_FDS), "MY_AGENT_S06_CONTROL_DIR": str(control),
               "MY_AGENT_S06_CAPACITY_PROBE": str(root / "capacity_refusals.json")}
    saved = {key: os.environ.get(key) for key in patched}
    provider = FakeProvider(root / "provider", length=1, long_stream_length=16)
    provider.start()
    provider.script = _PromptScript(provider)
    gateway = _SampleGateway(root / "gateway", provider, _PARAMS, _GATEWAY_CONFIG)
    try:
        os.environ.update(patched)
        try:
            gateway.start()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        locks = SessionLockStore(gateway.home / "session_lock" / "private_chat_locks.db")

        def web(owner):
            locks.set_password_hash(owner, "synthetic-fixture-hash")
            locks.record_activity(owner)
            return gateway.headers(owner, "web")

        yield SimpleNamespace(gateway=gateway, provider=provider, control=control, paths=gateway.paths(),
                              base=gateway.base_url, web=web, probe=root / "capacity_refusals.json")
    finally:
        provider.release.set()
        gateway.close()
        provider.close()


def _control(g, headers, command, conversation, message_id, timeout=_WAIT):
    return json_request(g.base, "/control", {"command": command, "conversation_id": conversation,
                                            "metadata": {"message_id": message_id}}, headers=headers, timeout=timeout)


def _ask(g, headers, prompt, conversation, message_id):
    status, body = json_request(g.base, "/ask", {"prompt": prompt, "conversation_id": conversation,
                                                "metadata": {"message_id": message_id}, "delivery_intent": "queue",
                                                "verbose_level": "off"}, headers=headers, timeout=_WAIT)
    assert status in (200, 202) and body.get("request_id"), (status, body)
    return body["request_id"]


def _held(g, name):
    try:
        wait_until(lambda: any(row.get("gate_name") == name and row.get("waiting")
                               for row in list(g.provider.records)), _WAIT, 0.05)
    except AssertionError as error:
        rows = [{"probe": row["is_probe"], "gate": row.get("gate_name"), "waiting": row.get("waiting"),
                 "task": next((str(m.get("content", ""))[:120] for m in reversed(row["body"].get("messages", []))
                               if m.get("role") == "user" and str(m.get("content", "")).startswith("# User Task")), "")}
                for row in list(g.provider.records)[-6:]]
        log = (g.gateway.root / "gateway-process.log").read_text(errors="replace")[-3000:]
        raise AssertionError(f"model call {name!r} never held; provider tail={rows}; "
                             f"pending={len(list(g.paths.inbox.glob('*.json')))}; log tail={log}") from error


def _fresh_status(g, headers, conversation, tag, since):
    """轮询 /status 直到快照在 since 之后发布（读视图对目录变化先返回旧快照，再在后台重建）。"""
    deadline, attempt = time.monotonic() + _WAIT, 0
    while True:
        attempt += 1
        status, body = _control(g, headers, "/status", conversation, f"{tag}-{attempt}")
        published = float((body.get("read_view") or {}).get("published_at") or 0.0)
        if status == 200 and published >= since:
            return body
        if time.monotonic() > deadline:
            raise AssertionError(f"status snapshot never refreshed: {status} {body}")
        time.sleep(0.2)


def _status_state(body):
    return (body.get("task_status") or {}).get("state") if body.get("ok") else body.get("error_code")


# 函数用途: 轮询 /status 直到得到确定答案（不是覆盖未知）或超时，返回最后一次的正文。
def _settled_status(g, headers, conversation, tag, since):
    deadline, attempt = time.monotonic() + _WAIT, 0
    while True:
        attempt += 1
        body = _fresh_status(g, headers, conversation, f"{tag}-{attempt}", since)
        if _status_state(body) != "CONVERSATION_STATUS_COVERAGE_UNKNOWN" or time.monotonic() > deadline:
            return body
        time.sleep(0.2)


def test_sample1_status_survives_non_json_entries(sample_gateway):
    g = sample_gateway
    headers = g.web("s06-status")
    # 先用另一个会话等活动索引就绪，避免把冷启动缺口当成非 JSON 目录项退化。
    ready = _settled_status(g, headers, "s06-index-ready", "s1a-ready", time.time())
    assert _status_state(ready) == "idle", ready
    junk = [folder / f"s06-junk-{index:03d}.lock" for folder in (g.paths.inbox, g.paths.processing)
            for index in range(130)]
    since = time.time()
    for path in junk:
        path.write_text("")
    try:
        body = _fresh_status(g, headers, "s06-status-a", "s1a", since)
        assert all(path.is_file() for path in junk)
        assert not any(path for folder in (g.paths.inbox, g.paths.processing) for path in folder.glob("*.json"))
    finally:
        for path in junk:
            path.unlink(missing_ok=True)
    observation = _baseline("1-non-json", {
        "junk_entries": {"pending": 130, "processing": 130}, "real_requests": 0,
        "observed": _status_state(body), "target": "idle"})
    _require(observation["observed"] == "idle", observation)


def test_sample1_many_real_candidates_stay_fail_closed(sample_gateway):
    g = sample_gateway
    busy, observer = g.web("s06-busy"), g.web("s06-observer")
    _ask(g, busy, "s06-hold=s1b; fixture busy head", "s06-busy-a", "s1b-head")
    try:
        _held(g, "s1b")
        for index in range(139):
            _ask(g, busy, f"fixture busy queued {index}", "s06-busy-a", f"s1b-{index:03d}")
        queued = len(list(g.paths.inbox.glob("*.json")))
        since = time.time()
        # S5-1 之后：旁观 owner 只读自己的分片，别人的候选不再让它“未知”；写者占锁等瞬时缺口只容许轮询中出现。
        body = _settled_status(g, observer, "s06-observer-a", "s1b", since)
        busy_body = _fresh_status(g, busy, "s06-busy-a", "s1b-busy", since)
    finally:
        g.provider.release_phase("s1b")
    observation = _baseline("1-real-candidates", {
        "pending_json": queued, "observed": _status_state(body), "busy_observed": _status_state(busy_body),
        "target": "another owner's >128 candidates leave this owner exactly idle (S5-1); "
                  "the busy owner with >128 of its own is never idle"})
    assert queued > 128, observation
    assert observation["observed"] == "idle" and observation["busy_observed"] != "idle", observation


def _receipt_path(g, operation):
    return g.paths.root / "control_operations" / f"{operation}.json"


def _get_stop(g, headers, conversation, operation, *, timeout=_WAIT):
    return json_request(g.base, f"/control-status/{operation}",
                        headers={**headers, "X-Conversation-Id": conversation}, timeout=timeout)


def _assert_stop_identity(body, operation):
    assert operation and body["operation_id"] == body["receipt_id"] == operation, body
    assert body["kind"] == "stop", body


def _completed_stop(g, headers, conversation, operation, status, body):
    _assert_stop_identity(body, operation)
    assert status in (200, 202), (status, body)
    if status == 202:
        assert body["control_state"] in {"prepared", "executing", "stop_convergence_pending"}, body
    deadline = time.monotonic() + _WAIT
    while body["control_state"] != "completed":
        assert body["control_state"] in {"prepared", "executing", "stop_convergence_pending"}, body
        remaining = deadline - time.monotonic()
        assert remaining > 0, (operation, body)
        time.sleep(min(0.05, remaining))
        code, body = _get_stop(g, headers, conversation, operation, timeout=remaining)
        assert code == 200, (code, body)
        _assert_stop_identity(body, operation)
    facts = body["details"]["convergence"]
    assert body["delivery_status"] == "accepted" and facts["state"] == "completed", body
    assert facts["manifest_complete"] is True and facts["pending_count"] == 0 and facts["pending"] == [], facts
    assert facts["proofs"] == {
        "cancel_delivered": True, "physical_exit": True, "terminal_committed": True, "capacity_released": True,
    }, facts
    return body


def _assert_original_stop(g, receipt, operation, original, owner, conversation, message_id):
    assert receipt["operation_id"] == operation and receipt["state"] == "completed", receipt
    assert (receipt["owner_provider"], receipt["owner_id"], receipt["user_id"], receipt["conversation_id"],
            receipt["client_message_id"]) == ("web", owner, owner, conversation, message_id), receipt
    report = read_gateway_terminal_envelope_report(
        g.paths.terminal / f"{original}.json", request_id=original, include_sealed=True,
    )
    assert report.load_error is None and not report.durability_pending, report
    terminal = report.payload
    assert terminal["id"] == terminal["request_id"] == original and terminal["status"] == "interrupted", terminal
    authority = terminal["runtime_authority"]
    thread = terminal["conversation_claim"]["thread_id"]
    generation = [terminal["execution_attempt_id"], terminal["lease_epoch"], authority["agent_run_id"],
                  authority["attempt_id"]]
    assert all(generation) and thread == receipt["conversation_thread_id"], (thread, generation, receipt)
    manifest = receipt["stop_manifest"]
    assert manifest["complete"] is True and manifest["frozen_at"] > 0, manifest
    assert manifest["stop_requests"] == [original] and manifest["stop_request_generations"] == {original: generation}
    assert manifest["stop_attempts"] == [[thread, authority["agent_run_id"], authority["attempt_id"]]], manifest
    assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [original], manifest


def test_sample2_get_and_same_id_retry_do_not_freeze_an_executing_stop(sample_gateway):
    g = sample_gateway
    owner, conversation, message_id = "s06-stop", "s06-stop-a", "s2a-stop"
    headers = g.web(owner)
    original = _ask(g, headers, "s06-hold=s2a; fixture held", conversation, "s2a-ask")
    _held(g, "s2a")
    try:
        status, stop = _control(g, headers, "/stop", conversation, message_id)
        operation = stop.get("operation_id")
        _completed_stop(g, headers, conversation, operation, status, stop)
        path = _receipt_path(g, operation)
        # 收齐原操作退出证据后，再模拟已越过副作用边界但尚未发布结果的执行中回执。
        completed = json.loads(path.read_text())
        _assert_original_stop(g, completed, operation, original, owner, conversation, message_id)
        payload = {**completed, "state": "executing", "stop_manifest": {**completed["stop_manifest"], "acted": None}}
        payload.pop("result", None)
        payload.pop("error", None)
        # GET 可以恢复后台义务。暂缓该操作的后台推进，单独核对 GET 和显式同 ID 重入。
        pause = g.control / f"pause-stop-maintenance-{operation}"
        pause.touch()
        try:
            write_json_file_atomic(path, payload)
            before = path.read_bytes()
            get_status, get_body = _get_stop(g, headers, conversation, operation)
            mutated_by_get = path.read_bytes() != before
            after_get = json.loads(path.read_text())
            assert get_status == 200 and get_body["control_state"] == "executing", (get_status, get_body)
            _assert_stop_identity(get_body, operation)
            retry_status, retry = _control(g, headers, "/stop", conversation, message_id)
        finally:
            pause.unlink()
        _completed_stop(g, headers, conversation, operation, retry_status, retry)
        after_retry = json.loads(path.read_text())
        _assert_original_stop(g, after_retry, operation, original, owner, conversation, message_id)
        assert after_retry["stop_manifest"] == completed["stop_manifest"], after_retry
    finally:
        g.provider.release_phase("s2a")
    observation = _baseline("2-executing-stop", {
        "first_stop": {"http": status, "state": stop["control_state"]},
        "first_stop_state": completed["state"],
        "get": {"http": get_status, "error_code": get_body.get("error_code"), "mutated_receipt": mutated_by_get,
                "state_after": after_get.get("state"), "error_after": (after_get.get("error") or {}).get("error_code")},
        "retry": {"http": retry_status, "error_code": retry.get("error_code"), "state_after": after_retry.get("state"),
                  "error_after": (after_retry.get("error") or {}).get("error_code")},
        "target": "GET leaves the receipt byte-identical; a same-id retry advances the frozen targets"})
    _require(not mutated_by_get and after_retry.get("state") != "terminal_unknown", observation)


def test_sample2_old_stop_retry_never_stops_a_later_task(sample_gateway):
    g = sample_gateway
    owner, conversation, message_id = "s06-stop-guard", "s06-stop-b", "s2b-stop"
    headers = g.web(owner)
    original = _ask(g, headers, "s06-hold=s2b1; fixture first", conversation, "s2b-first")
    _held(g, "s2b1")
    try:
        status, stop = _control(g, headers, "/stop", conversation, message_id)
        operation = stop.get("operation_id")
        _completed_stop(g, headers, conversation, operation, status, stop)
        path = _receipt_path(g, operation)
        completed = json.loads(path.read_text())
        _assert_original_stop(g, completed, operation, original, owner, conversation, message_id)
    finally:
        g.provider.release_phase("s2b1")
    later = _ask(g, headers, "s06-hold=s2b2; fixture later", conversation, "s2b-later")
    assert later != original
    _held(g, "s2b2")
    before_retry = path.read_bytes()
    try:
        retry_status, retry = _control(g, headers, "/stop", conversation, message_id)
        _completed_stop(g, headers, conversation, operation, retry_status, retry)
        assert path.read_bytes() == before_retry, retry
        since = time.time()
        running = _fresh_status(g, headers, conversation, "s2b", since)
    finally:
        g.provider.release_phase("s2b2")
    terminal = g.paths.terminal / f"{later}.json"
    wait_until(terminal.is_file, _WAIT, 0.05)
    final_record = json.loads(terminal.read_text())
    assert final_record["request_id"] == later, final_record
    final = final_record.get("status")
    observation = _baseline("2-later-task", {
        "first_stop": {"http": status, "state": stop["control_state"]},
        "retry": {"http": retry_status, "operation_id_same": retry.get("operation_id") == operation},
        "later_task_state_after_retry": _status_state(running), "later_task_terminal": final})
    assert retry.get("operation_id") == operation, observation
    assert observation["later_task_state_after_retry"] == "running", observation
    assert final != "interrupted", observation


def _tool_message(g, call_id):
    for row in list(g.provider.records):
        for message in row["body"].get("messages", []):
            if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
                return str(message.get("content", ""))
    return None


def test_sample3_local_db_capacity_refusal_is_typed_not_started(sample_gateway):
    g = sample_gateway
    headers = g.gateway.headers()
    request_id = _ask(g, headers, "s06-hold=s3; s06-tool=list_files; fixture tool question", "s06-ldb", "s3-ask")
    _held(g, "s3")
    # 只占满本回合工作区的 local.db（local/main 的工作区），不碰进程级上限与其它库；钩子把第一次落在工具前账本
    # 求值上的拒绝交给调用方后立即归还，回退结果因此能落库并作为工具结果回送模型。
    write_text_file_atomic(
        g.control / "hold", "owners/local/main/workspace/runtime/workspaces/*/local_store/local.db")
    released = g.control / "released"

    def release_reason():
        return released.read_text() if released.is_file() else ''

    try:
        wait_until((g.control / "held").is_file, _WAIT, 0.05)
        held = json.loads((g.control / "held").read_text())
        assert held and all(count > 0 for count in held.values()), held
        status_code, status_body = json_request(g.base, "/status", timeout=_WAIT)
        g.provider.release_phase("s3")
        wait_until(release_reason, _WAIT, 0.05)
    finally:
        if not release_reason():
            (g.control / "release").write_text("1")
            wait_until(release_reason, _WAIT, 0.05)
    released_by = release_reason()
    refused = json.loads((g.control / "refused.json").read_text())
    terminal = g.paths.terminal / f"{request_id}.json"
    wait_until(terminal.is_file, _WAIT, 0.05)
    content = _tool_message(g, "s06-list_files") or ""
    final = json.loads(terminal.read_text())
    # 修正后的 B5 探针（另一线程分类）对同一批拒绝的口径：占满期间是“只有预约、无物理连接”主导。
    # 占满时钩子自己的最后一次预约被拒一次，工具前账本求值被拒一次。
    wait_until(lambda: g.probe.is_file() and sum(
        row["db_lane"] == "local.db:ordinary" for row in json.loads(g.probe.read_text())["recent"]) >= 2, _WAIT, 0.05)
    probe = json.loads(g.probe.read_text())
    rows = (status_body.get("health") or {}).get("sqlite", {}).get("top", {})
    codes = sorted(set(re.findall(r"[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+", content)))
    observation = _baseline("3-local-db-refusal", {
        "held_reservations": sorted(held.values()), "released_by": released_by,
        "refusals_while_held": [{key: row[key] for key in ("reason", "pre_tool_ledger")} for row in refused],
        "pre_tool_refusal_frames": next((row["frames"] for row in refused if row["pre_tool_ledger"]), []),
        "status_http": status_code,
        "corrected_b5_probe": [row for row in probe["recent"] if row["db_lane"] == "local.db:ordinary"],
        "health_local_db_rows": {label: row for label, row in rows.items() if label.startswith("local.db#")},
        "tool_result_codes": codes, "tool_result_excerpt": content[:800],
        "effect_outcome": re.findall(r"effect_outcome[\"'=: ]+(\w+)", content)[:3],
        "handler_executed": re.findall(r"handler_executed[\"'=: ]+(\w+)", content)[:3],
        "terminal": {"ok": (final.get("terminal_response") or final).get("ok"),
                     "error_code": (final.get("terminal_response") or final).get("error_code")},
        "target": "RUNTIME_DB_RECOVERY_DEFERRED / not_started / handler_executed=false, never INTERNAL_ERROR"})
    # 先确认样例真的复现了“工具前账本求值被容量拒绝”，再判断分型。
    assert released_by == "pre_tool_ledger" and content, observation
    _require("RUNTIME_DB_RECOVERY_DEFERRED" in codes and "INTERNAL_ERROR" not in codes
             and "not_started" in content, observation)


def _gateway_fds_for_peer(pid, peer_port):
    listing = subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP"], capture_output=True, text=True,
                             timeout=30).stdout
    return [int(match.group(1)) for line in listing.splitlines() if f":{peer_port}" in line and "->" in line
            for match in [re.search(r"\s(\d+)u\s", line)] if match]


def _sse_active(g):
    status, body = json_request(g.base, "/status", timeout=_WAIT)
    return ((body.get("health") or {}).get("http") or {}).get("sse_active")


def test_sample4_high_numbered_healthy_stream_survives_and_leaving_client_is_reclaimed(sample_gateway):
    import http.client

    g = sample_gateway
    headers = g.gateway.headers(channel="feishu", user="s06-stream")
    connection = http.client.HTTPConnection("127.0.0.1", int(g.base.rsplit(":", 1)[1]), timeout=_WAIT)
    connection.request("POST", "/client/business/stream",
                       json.dumps({"filter": {}, "request_id": "s06-stream-1"}).encode(),
                       {"Content-Type": "application/json", **headers})
    # 流式响应会把连接移交给 response（connection.sock 随后置空），先留住 socket。
    sock = connection.sock
    peer_port = sock.getsockname()[1]
    response = connection.getresponse()
    try:
        assert response.status == 200, (response.status, response.read()[:300])
        first = response.fp.readline()
        fds = _gateway_fds_for_peer(g.gateway.proc.pid, peer_port)
        # 健康流必须撑过至少一次空闲心跳：服务端在 ≥1024 的 FD 上经历多轮等待后仍能写出下一帧。
        sock.settimeout(_HEARTBEAT_WAIT)
        started = time.monotonic()
        try:
            alive = response.fp.readline() != b""
        except TimeoutError:
            alive = False
        heartbeat_seconds = round(time.monotonic() - started, 2)
        active_during = _sse_active(g)
    finally:
        response.close()
        sock.close()
        connection.close()
    deadline, active_after = time.monotonic() + 60, None
    while time.monotonic() < deadline:
        active_after = _sse_active(g)
        if active_after == 0:
            break
        time.sleep(0.5)
    observation = _baseline("4-high-fd-stream", {
        "first_frame_bytes": len(first), "gateway_fds_for_stream": fds, "next_frame_after_seconds": heartbeat_seconds,
        "alive_after_wait": alive,
        "sse_active_during": active_during, "sse_active_after_close": active_after})
    assert first and fds and min(fds) >= 1024, observation
    assert alive and active_during == 1, observation
    assert active_after == 0, observation


def test_corrected_b5_probe_splits_occupancy_by_lease_state(tmp_path, monkeypatch):
    """N14：cached 不等于 idle。借出中的缓存条目算 in_use，裸预约算 bare，等待队列按 (path, lane) 计。"""
    from agent_py_agent.tests.support.capacity_refusal_probe import CapacityRefusalProbe

    # 容量探针验证本用例真实连接的占用，前序用例留下的缓存不能耗尽它的缓存名额。
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", sqlite_pool._Registry())
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    probe = CapacityRefusalProbe(tmp_path / "probe.json")
    path = tmp_path / "probe.sqlite"
    pool = sqlite_pool.PooledSqlite(path, ensure_schema=lambda _db: None, verify_open=lambda: sqlite3.connect(
        path, check_same_thread=False, cached_statements=0))
    tickets = []
    try:
        with pool.checkout() as conn:
            conn.execute("select 1").fetchone()
            # 借出中的连接已登记为 cached（B5 原探针会把它当闲置）。
            assert sqlite_pool._CAPACITY.cached[pool.path] >= 1
            while True:
                try:
                    tickets.append(sqlite_pool.reserve_sqlite_connection(pool.path))
                except RuntimeDatabaseDeferred:
                    break
            # 分类在探针自己的线程里进行；等它读完状态再归还连接。
            wait_until(lambda: len(probe.recent) >= 1, _WAIT, 0.01)
        with pytest.raises(RuntimeDatabaseDeferred):
            sqlite_pool.reserve_sqlite_connection(pool.path)
        wait_until(lambda: len(probe.recent) >= 2, _WAIT, 0.01)
    finally:
        probe.close()
        for ticket in tickets:
            ticket.release()
        sqlite_pool.invalidate(path)
    rows = [row for row in probe.recent if row["db_lane"] == "probe.sqlite:ordinary"]
    observation = _baseline("b5-probe-definitions", {"rows": rows, "totals": {
        key: dict(value) if hasattr(value, "items") else value for key, value in probe.totals.items()}})
    assert len(rows) == 2, observation
    in_use, idle = rows[0]["occupancy"], rows[1]["occupancy"]
    assert in_use["in_use"] == 1 and in_use["idle"] == 0 and in_use["bare"] == len(tickets), observation
    assert idle["in_use"] == 0 and idle["idle"] == 1 and idle["bare"] == len(tickets), observation
    assert rows[0]["dominant"] == rows[1]["dominant"] == "bare", observation
    assert json.loads((tmp_path / "probe.json").read_text())["refusals"] >= 2


def test_sample5_rolled_back_tail_does_not_expire_a_live_segment(tmp_path):
    from agent_py_agent.agent.local_storage import LocalStore, maintenance
    from agent_py_agent.agent.local_storage.events import event_segments_dir

    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    with store._connection() as conn:
        committed = [store._record_event(conn, "s06", f"record-{index}", {"index": index}).event_id
                     for index in range(3)]
        conn.commit()
    # 段尾事件：INSERT 后追加 JSONL，随后调用方事务回滚——表里没有它，流水里有。
    with store._connection() as conn:
        rolled_back = store._record_event(conn, "s06", "rolled-back", {}).event_id
        conn.rollback()
    directory = event_segments_dir(store.events_path)
    directory.mkdir(parents=True, exist_ok=True)
    segment = directory / "2020-01-01.jsonl"
    os.rename(store.events_path, segment)
    with store._connection() as conn:
        live = [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY seq")]
    lines = len(segment.read_text().splitlines())
    result = maintenance._expire_event_segments(store, 64 * 1024)
    observation = _baseline("5-rolled-back-tail", {
        "segment_lines": lines,
        "committed_in_table": live == committed, "tail_in_table": rolled_back in live,
        "removed_segments": result["removed_segments"], "segment_exists_after": segment.exists(),
        "target": "keep the segment while any of its event ids is still in the table"})
    assert observation["committed_in_table"] and not observation["tail_in_table"], observation
    _require(segment.exists(), observation)


def _refusal():
    return RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                   effect_scope="database_connection_admission", effect_outcome="not_started")


def _fifo_race(*, mask_cancel_check, monkeypatch):
    from agent_py_agent.agent.concurrency.interrupt import set_interrupt

    ledger = sqlite_pool._CapacityLedger()
    key = (Path("/s06/owners/a/local.db"), "ordinary")
    events, head_in, release_head = [], threading.Event(), threading.Event()
    waiter_errors = []
    if mask_cancel_check:
        # 模拟“唤醒源与取消判断不一致”：例如收尾屏蔽（S1-3）期间唤醒照常触发，但取消判断被屏蔽。
        monkeypatch.setattr(sqlite_pool, "check_read_cancelled", lambda: None)

    def head():
        with ledger.fifo_turn(key, time.monotonic() + _WAIT, _refusal(), cancellable=True):
            events.append("head-enter")
            head_in.set()
            release_head.wait(_WAIT)
            events.append("head-exit")

    def waiter():
        try:
            with ledger.fifo_turn(key, time.monotonic() + _WAIT, _refusal(), cancellable=True):
                events.append("waiter-enter")
        except (InterruptedError, RuntimeDatabaseDeferred) as error:
            waiter_errors.append(type(error).__name__)

    head_thread = threading.Thread(target=head)
    head_thread.start()
    assert head_in.wait(_WAIT)
    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    wait_until(lambda: ledger.snapshot()["sqlite_queued"] == 2, _WAIT, 0.01)
    set_interrupt(True, thread_id=waiter_thread.ident)
    waiter_thread.join(2.0)
    overtook = "waiter-enter" in events and "head-exit" not in events
    release_head.set()
    head_thread.join(_WAIT)
    waiter_thread.join(_WAIT)
    set_interrupt(False, thread_id=waiter_thread.ident)
    return {"events": events, "overtook_head": overtook, "waiter_errors": waiter_errors}


def test_sample6_interrupted_waiter_leaves_without_entering(monkeypatch):
    observation = _baseline("6-consistent-cancel", _fifo_race(mask_cancel_check=False, monkeypatch=monkeypatch))
    assert not observation["overtook_head"] and observation["waiter_errors"] == ["InterruptedError"], observation


def test_sample6_fifo_waiter_never_overtakes_the_head(monkeypatch):
    observation = _baseline("6-masked-cancel", _fifo_race(mask_cancel_check=True, monkeypatch=monkeypatch))
    _require(not observation["overtook_head"], observation)


if __name__ == "__main__":  # pragma: no cover - 便于手工录制基线
    sys.exit(pytest.main([__file__, "-rA"]))
