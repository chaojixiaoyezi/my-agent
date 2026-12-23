"""Replay declarative actions through the real Gateway HTTP and durable queue surfaces."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date
from itertools import islice
from pathlib import Path

from agent_py_agent.tests.kept_helpers import kept_exists, kept_json, kept_text
from agent_py_agent.tests.slo.fake_provider import FakeProvider
from agent_py_agent.tests.slo.load import GatewayProcess, durable_receipt, json_request, wait_until

from .normalize import normalize
from .recorder import Recorder

_STOP_EXIT_PROOFS = ("cancel_delivered", "physical_exit", "terminal_committed", "capacity_released")


def _stop_receipt(row, target, *, operation_id=None, bound=False):
    """核对原停止操作身份。等待中的回执可以拿不到目标或尚未送达。"""
    operation = row.get("operation_id")
    assert isinstance(operation, str) and operation and row.get("receipt_id") == operation, row
    assert operation_id is None or operation == operation_id, row
    assert row.get("kind") == "stop" and type(row.get("ok")) is bool, row
    state, delivery = row.get("control_state"), row.get("delivery_status")
    assert state in {"prepared", "executing", "stop_convergence_pending", "completed"}, row
    assert delivery in {"unknown", "accepted"}, row
    convergence = row.get("details", {}).get("convergence", {})
    proofs = convergence.get("proofs", {})
    request = row.get("request_id", "")
    if state in {"prepared", "executing"}:
        assert row["ok"] and delivery == "unknown" and not convergence, row
    if request != target:
        assert not bound and request == "" and delivery == "unknown", row
        if state not in {"prepared", "executing"}:
            assert state == "stop_convergence_pending" and convergence.get("manifest_complete") is False, row
            assert not any(proofs.get(key) is True for key in _STOP_EXIT_PROOFS), row
    if not row["ok"]:
        assert state == "stop_convergence_pending" and delivery == "unknown", row
    if state == "completed":
        assert request == target and row["ok"] and delivery == "accepted", row
        count = convergence.get("pending_count")
        assert convergence.get("manifest_complete") is True and type(count) is int and count == 0, row
        assert all(proofs.get(key) is True for key in _STOP_EXIT_PROOFS), row
    return operation, request == target, state, convergence


def _completed_child_session(child):
    attributes = child.get("attributes")
    session = attributes.get("runner_session") if isinstance(attributes, dict) else None
    if (not isinstance(session, dict) or session.get('schema_version') != 'runner_session_pool.v1'
            or session.get('run_id') != child.get('id') or session.get('status') != 'completed'
            or child.get('runner_active_attempt_id') != ''
            or any(type(session.get(key)) is not str or not session[key]
                   for key in ('attempt_id', 'launch_id', 'worker_birth_token'))):
        return None
    pid = session.get('worker_pid')
    if type(pid) is not int or pid <= 0:
        return None
    return session


def _child_worker_exited(child):
    """独立执行体必须证明原 PID 已消失，任务终态从不充当进程退出证明。"""
    session = _completed_child_session(child)
    if session is None or session.get("in_process") is not False:
        return False
    try:
        os.kill(session["worker_pid"], 0)
    except ProcessLookupError:
        return True
    return False  # 存活、PID复用或权限未知均不能当作该执行体已退出。


def _in_process_child_lease_finished(child, *, gateway_pid, gateway_birth_token):
    """共享宿主持续服务。原执行轮、续租和后台派工均已结清才允许下一请求。"""
    session = _completed_child_session(child)
    if (session is None or session.get("in_process") is not True or not gateway_birth_token
            or session["worker_pid"] != gateway_pid or session["worker_birth_token"] != gateway_birth_token):
        return False
    attributes = child["attributes"]
    authority = attributes.get("runtime_authority")
    launch = attributes.get("background_start")
    started, ended = session.get("started_at"), session.get("ended_at")
    return (isinstance(authority, dict) and authority.get("attempt_id") == session["attempt_id"]
            and isinstance(launch, dict) and launch.get("status") == "finished"
            and launch.get("attempt_id") == session["attempt_id"] and launch.get("launch_id") == session["launch_id"]
            and type(started) in (int, float) and type(ended) in (int, float) and 0 < started <= ended < float("inf"))


def replay_bounds(parameters):
    """Golden 的状态观察至少留 25 秒，并保留共享 SLO 更大的启动与清理预算。"""
    return {**parameters, "condition_seconds": max(25.0, parameters["condition_seconds"],
        parameters["startup_seconds"] + parameters["teardown_seconds"])}


def _shell_python():
    """Linux owner 沙箱只挂系统目录，不能使用 setup-python 的宿主 toolcache。"""
    executable = "/usr/bin/python3" if sys.platform.startswith("linux") else sys.executable
    assert os.access(executable, os.X_OK), f"golden shell interpreter unavailable: {executable}"
    return executable


def _linux_marker_host_pid(gateway_pid, namespace_pid, marker, *, proc_root=Path("/proc")):
    """只在本 Gateway 的有界进程树内把沙箱 PID 还原为宿主 PID，不扫描全机。"""
    pending, seen = [gateway_pid], set()
    while pending and len(seen) < 256:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        process = proc_root / str(pid)
        try:
            status = process.joinpath("status").read_text()
            namespace = next((line.split()[1:] for line in status.splitlines()
                              if line.startswith("NSpid:")), [])
            command = process.joinpath("cmdline").read_bytes()
            if namespace and int(namespace[-1]) == namespace_pid and os.fsencode(marker) in command:
                return pid
            # Popen 可能来自非主线程；只读主线程 children 会漏掉真正的 shell。
            for children in islice(process.joinpath("task").glob("*/children"), 256):
                pending.extend(int(child) for child in children.read_text().split())
        except FileNotFoundError:
            # 子进程或线程可在两次 procfs 读取间退出，交给下一轮观察。
            continue
    return None


@contextmanager
def _gateway_calendar(calendar_day):
    """只固定回放的目录日历分区；事件时间、租约、进程身份和超时继续使用真实时钟。"""
    from unittest.mock import patch

    from agent_py_agent.agent.memory_archive import storage
    from agent_py_agent.agent.user_space import context_bundle, run_workspace

    day = date.fromisoformat(calendar_day)

    class CalendarDate(date):
        @classmethod
        def today(cls):
            return day

    with (patch.object(context_bundle, "date", CalendarDate),
          patch.object(storage, "_date_key", lambda _created_at: day.isoformat()),
          patch.object(run_workspace, "_date_key", lambda _created_at: day.isoformat())):
        yield


@contextmanager
def _before_model_post_gate(path, alias):
    """测试子进程在正式发表模型等待检查点前停住一次。"""
    from threading import Event
    from unittest.mock import patch

    from agent_py_agent.agent.gateway_parts import request_continuation

    record_wait = request_continuation._record_model_wait

    def record(claim, model_call_id, phase, **kwargs):
        if phase != "prepared" or Path(path).exists():
            return record_wait(claim, model_call_id, phase, **kwargs)
        try:
            row = kept_json(claim.path)
        except FileNotFoundError:
            return record_wait(claim, model_call_id, phase, **kwargs)
        if row.get("metadata", {}).get("message_id") == alias:
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump({"pid": os.getpid(), "request_id": claim.request_id,
                               "execution_attempt_id": claim.execution_attempt_id,
                               "lease_epoch": claim.lease_epoch}, handle)
                Event().wait()
        return record_wait(claim, model_call_id, phase, **kwargs)

    with patch.object(request_continuation, "_record_model_wait", record):
        yield


@contextmanager
def _hold_background_main_ticks():
    """保持子代理完成事件真实入队，同时让本场景的前台调用独占 provider 脚本。"""
    from unittest.mock import patch

    from agent_py_agent.cli import gateway_loops

    def hold(_supervisor, stop_event, _poll_interval):
        stop_event.wait()

    with patch.object(gateway_loops, "_run_background_main_ticks", hold):
        yield


@contextmanager
def _before_child_dispatch_gate(release_path, timeout, poll):
    """固定创建回执的观察时点，放行后仍由原 worker 完成派工及收口。"""
    from unittest.mock import patch

    from agent_py_agent.agent.agent_core.orchestration.background import dispatch

    run_worker = dispatch._background_dispatch_worker_inner

    def wait_then_dispatch(request):
        wait_until(release_path.is_file, timeout, poll)
        return run_worker(request)

    with patch.object(dispatch, "_background_dispatch_worker_inner", wait_then_dispatch):
        yield


def _gateway_main():
    """在真实 Gateway 入口前安装测试日历，重启也从同一启动参数恢复。"""
    import runpy

    calendar_day = sys.argv.pop(1)
    gate_path = sys.argv.pop(1)
    gate_alias = sys.argv.pop(1)
    hold_background_main = sys.argv.pop(1) == "hold"
    dispatch_release, timeout, poll = (sys.argv.pop(1) for _ in range(3))
    with ExitStack() as gates:
        gates.enter_context(_gateway_calendar(calendar_day))
        if gate_path:
            gates.enter_context(_before_model_post_gate(gate_path, gate_alias))
        if hold_background_main:
            gates.enter_context(_hold_background_main_ticks())
        if dispatch_release:
            gates.enter_context(_before_child_dispatch_gate(Path(dispatch_release), float(timeout), float(poll)))
        runpy.run_module("agent_py_agent", run_name="__main__", alter_sys=True)


class ReplayGatewayProcess(GatewayProcess):
    def __init__(self, root, provider, parameters, overrides=None, *, before_model_post_alias="",
                 hold_background_main=False, hold_child_dispatch=False):
        super().__init__(root, provider, parameters, overrides)
        self.before_model_post = Path(root) / "before-model-post.json" if before_model_post_alias else None
        self.before_model_post_alias = before_model_post_alias
        self.hold_background_main = hold_background_main
        self.child_dispatch_release = Path(root) / "child-dispatch-release" if hold_child_dispatch else None
        from agent_py_agent.tests.support.ci_authenticated_gateway import seed_gateway_credential

        # 回放宿主先沿正式生成入口准备私有凭据，客户端不能仅凭匿名/status成功推断它已存在。
        # 子进程仍幂等读取同一文件，请求照常经真实认证，不在读取失败时临时补发或降级。
        seed_gateway_credential(self.home)

    def _command(self):
        command = super()._command()
        calendar_day = self.parameters["calendar_day"]
        bootstrap = "from agent_py_agent.tests.golden.replayer import _gateway_main; _gateway_main()"
        return [command[0], "-c", bootstrap, calendar_day, str(self.before_model_post or ""),
                self.before_model_post_alias, "hold" if self.hold_background_main else "",
                str(self.child_dispatch_release or ""), str(self.parameters["condition_seconds"]),
                str(self.parameters["poll_seconds"]), *command[3:]]


class Replayer:
    # LLM: Scenario roots are exclusive test directories; no installed or live user Gateway is used.
    # 函数用途: Bind the scenario, real isolated process, fake provider and evidence recorder.
    def __init__(self, root, scenario, fixture_parameters):
        self.root, self.scenario = Path(root), scenario
        # 直接调用回放也执行同一预算规则，不能绕过 fixture 退回共享 SLO 的短等待。
        self.bounds = replay_bounds(fixture_parameters)
        self.recorder = Recorder(self.root / "evidence")
        self.stop_observations = Recorder(self.recorder.root / "control_status")
        self.requests, self.aliases, self.last_stopped, self.delivered = {}, {}, None, set()
        # 持有的 provider 阶段必须晚于观察超时，不能在被测状态尚未观察到时自行结束。
        script = [{**entry, "deadline_seconds": max(float(entry.get("deadline_seconds", 0)),
            self.bounds["condition_seconds"] + self.bounds["teardown_seconds"])}
                  if entry.get("wait_for_release") else entry for entry in scenario["fake_model_script"]]
        self.provider = FakeProvider(self.root / "provider", script=script,
                                     teardown_seconds=self.bounds["teardown_seconds"])
        self.gateway = None

    # LLM: HTTP is the only ingress; complete wire bodies are retained separately from semantic trace fields.
    # 函数用途: Send one authenticated client action and record its actual response and receipt.
    def call(self, path, body, *, session="main", stop_target=None):
        self.recorder.raw("client_request", {"path": path, "body": body})
        self.recorder.event("client", "request_sent", method="POST", path=path, session_id=session,
            client_message_id=body.get("metadata", {}).get("message_id"),
            text=body.get("prompt", body.get("command", "")))
        status, result = json_request(self.gateway.base_url, path, body, headers=self.gateway.headers(),
                                      timeout=self.bounds["condition_seconds"])
        self.recorder.raw("client_response", {"status": status, "body": result})
        assert status in {200, 202}, result
        if stop_target is not None:
            op, _, state, _ = _stop_receipt(result, stop_target)
            assert status == 202 or state == "completed", result
            self.recorder.event("client", "stop_operation_accepted", receipt_id=op, session_id=session)
            return result
        self.recorder.event("client", "response", request_id=result.get("request_id") or None,
            receipt_id=result.get("receipt_id"), session_id=session, status_code=status, ok=result.get("ok"),
            delivery_status=result.get("delivery_status"), input_state=result.get("input_state"),
            disposition=result.get("disposition"), control_state=result.get("control_state"),
            error_code=result.get("error_code"), control_kind=result.get("kind"))
        return result

    # LLM: IDs and epochs come from an actually read queue record, not from scenario expectations.
    # 函数用途: Load the current durable record for an exact request.
    def payload(self, request_id, *, terminal=False):
        from agent_py_agent.agent.gateway_parts.response_renderer import (
            read_gateway_terminal_envelope_report,
        )

        paths = self.gateway.paths()
        name = f"{request_id}.json"
        if not terminal:
            try:
                return kept_json(paths.processing / name)
            except FileNotFoundError:
                pass

        # 不依赖散件寿命，使用 Gateway 的原终态校验及只读封段查找。
        report = read_gateway_terminal_envelope_report(paths.terminal / name, request_id=request_id, include_sealed=True)
        if report.lock_busy or report.transient or report.durability_pending:
            return None
        assert report.load_error is None, report.load_error
        if report.payload or terminal:
            return report.payload or None

        # 仅在原终态确实不存在时读取入队原件，避免残留记录遮住已提交结果。
        try:
            return kept_json(paths.inbox / name)
        except FileNotFoundError:
            return None

    def wait_terminal_payload(self, request_id):
        return wait_until(lambda: self.payload(request_id, terminal=True),
                          self.bounds["condition_seconds"], self.bounds["poll_seconds"])

    # LLM: The production conversation claim binds the session and execution independently of request id reuse.
    # 函数用途: Extract the actual immutable execution fence for recorder events.
    def fence(self, row):
        return {"request_id": row["id"], "thread_id": row.get("conversation_claim", {}).get("thread_id"),
                "execution_attempt_id": row.get("execution_attempt_id"), "lease_epoch": row.get("lease_epoch", 0)}

    # LLM: A durable receipt is required even for requests that complete before the next poll.
    # 函数用途: Submit one queued question and bind its symbolic alias to the actual request identity.
    def ask(self, step):
        session, alias = step.get("session", "main"), step["ref"]
        before_calls = sum(not row["is_probe"] for row in self.provider.records)
        result = self.call("/ask", {"prompt": step.get("text", "fixture-question"),
            "conversation_id": session, "metadata": {"message_id": alias}, "delivery_intent": "queue",
            "client_capabilities": {"tool_approval": self.scenario.get("interactive_approvals", False)}}, session=session)
        assert durable_receipt(result, self.gateway.paths()), result
        request_id = result["request_id"]
        self.aliases[alias] = request_id
        self.requests[request_id] = {"session": session, "started": False, "finished": False,
                                     "provider_count_before": before_calls}
        row = wait_until(lambda: self.payload(request_id), self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        self.recorder.raw("request_file", row)
        if step.get("wait") == "completed":
            child_phase = step.get("release_provider_after_child")
            with self._parent_closeout_after_committed_child(request_id, child_phase) if child_phase else nullcontext():
                terminal = self.complete(alias, work_pending=step.get("expected_status") == "work_pending")
                if child_phase:
                    assert terminal["capability_closeout"]["acknowledged"] is True, terminal
        elif step.get("wait") == "provider_request":
            # 默认观察本请求的首个模型 POST；provider_call=n 观察第 n 个（例如工具执行后的再次采样）。
            calls = int(step.get("provider_call", 1))
            wait_until(lambda: sum(not row["is_probe"] for row in self.provider.records) >= before_calls + calls,
                       self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            with self.provider.condition:
                record = [row for row in self.provider.records if not row["is_probe"]][before_calls + calls - 1]
                self.requests[request_id]["provider_turn"] = record["turn"]
                self.requests[request_id]["provider_calls"] = calls
            self.observe_start(request_id)

    # LLM: The start observation records a claimed execution only after its execution id is durable.
    # 函数用途: Capture the real processing fence once per execution.
    def observe_start(self, request_id):
        def claimed():
            row = self.payload(request_id)
            if row and row.get("execution_attempt_id") and row.get("conversation_claim", {}).get("thread_id"):
                return row
            return None

        row = wait_until(claimed, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        state = self.requests[request_id]
        if not state["started"]:
            previous = self.last_stopped
            fields = {} if previous is None else {"previous_request_id": previous["request_id"],
                "previous_execution_attempt_id": previous["execution_attempt_id"], "happens_after": [previous["edge"]]}
            self.recorder.raw("processing_file", row)
            self.recorder.event("queue", "attempt_start", **self.fence(row), state="processing", **fields)
            state["started"] = True
        return row

    # LLM: Acknowledgement is not exit; canonical terminal capability closeout is verified separately.
    # 函数用途: Read completion, record the terminal fence, and deliver a deduplicated fake adapter receipt.
    def complete(self, alias, *, cancelled=False, uncertain=False, work_pending=False):
        request_id = self.aliases[alias]
        self.observe_start(request_id)
        row = self.wait_terminal_payload(request_id)
        state = self.requests[request_id]
        if state["finished"]:
            return row
        if state.get("restart_before_provider_post"):
            assert sum(not record["is_probe"] for record in self.provider.records) == state["provider_count_before"] + 1
        self.recorder.provider(self.provider, until=row["completed_at"], **self.fence(row))
        closeout = row.get("capability_closeout")
        response = row["terminal_response"]
        delivery = response.get("response") if row.get("ok") else None
        foreground = {}
        if cancelled:
            assert closeout and closeout.get("acknowledged") is True, row
            if "shell_pid" in state:
                self.prove_process_exit({"target": alias})
            if "stop" in state:
                delivered, session, original_fence = state["stop"]
                assert self.fence(row) == original_fence, row
                self._wait_stop(delivered, request_id, session, exit_required=True)
            edge = self.recorder.event("queue", "exit_proof", **self.fence(row), confirmed=True,
                proof_kind="canonical_capability_and_exact_pid_absent" if "shell_pid" in state else "canonical_capability_closeout")
            self.last_stopped = {**self.fence(row), "edge": edge}
        elif uncertain:
            assert row["status"] == "failed" and row["ok"] is False, row
            assert response["error_code"] == "ACTIVE_TURN_OUTCOME_UNCERTAIN", response
            assert response["side_effect_state"] == "unknown", response
        elif work_pending:
            flags = {"foreground_ended": True, "work_pending": True}
            assert row["status"] == response["status"] == "work_pending" and row["ok"] is response["ok"] is False, row
            assert row["turn_phase"] == response["turn_phase"] == "closed", row
            assert row["foreground_work"] == response["foreground_work"] == {**flags, "wakeable_root": request_id}, row

            def committed_result():
                code, result = json_request(self.gateway.base_url, f"/result/{request_id}",
                    headers=self.gateway.headers(), timeout=self.bounds["probe_seconds"])
                if code == 202:
                    assert (result["request_id"], result["status"], result["status_phase"]) == (request_id, "waiting", "closing"), result
                    return None
                assert code == 200 and result["status"] == "work_pending" and result["ok"] is False, result
                return result

            public = wait_until(committed_result, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            assert public["foreground_work"] == row["foreground_work"] and not public["error"], public
            delivery = public["channel_delivery"]["content"]
            assert delivery == response["response"], public
            self.recorder.raw("foreground_result", public)
            foreground = {"foreground_work": flags}
        else:
            assert row["status"] == "done" and row.get("ok") is True, row
        self.recorder.raw("terminal_file", row)
        for input_id in state.get("steer_inputs", []):
            # LLM: Pending ingress is not acceptance; a non-cancelled turn must actually consume its steering input.
            # 函数用途: Verify the original input's durable final disposition without resending it.
            def disposition():
                status, receipt = json_request(self.gateway.base_url, f"/input-status/{input_id}",
                    headers=self.gateway.headers(), timeout=self.bounds["probe_seconds"])
                if status != 200:
                    return None
                if receipt.get("input_state") == "consumed" or cancelled and receipt.get("input_state") == "terminal_unknown":
                    return receipt
                return None
            receipt = wait_until(disposition, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            assert receipt["target_turn_id"] == request_id, receipt
            self.recorder.raw("steer_input_receipt", receipt)
            self.recorder.event("client", "input_disposition", **self.fence(row), input_request_id=input_id,
                input_state=receipt["input_state"], delivery_status=receipt["delivery_status"])
        self.recorder.session_and_tools(self.gateway.home, self.gateway.paths(), self.fence(row))
        self.recorder.event("queue", "attempt_terminal", **self.fence(row), state=row["status"],
            disposition="committed", response=response.get("response"), ok=row.get("ok"),
            tool_calls=response.get("tool_calls", 0), tool_rounds=response.get("tool_rounds", 0),
            attempts=row.get("attempts", 0), closeout_acknowledged=bool(closeout and closeout.get("acknowledged")),
            **foreground)
        if delivery and delivery.strip() and request_id not in self.delivered:
            self.delivered.add(request_id)
            receipt_id = hashlib.sha256((request_id + ":fixture-im").encode()).hexdigest()
            outbox = {"request_id": request_id, "receipt_id": receipt_id, "content": delivery, "effect_kind": "im_send"}
            (self.root / "evidence" / f"outbox-{len(self.delivered)}.json").write_text(json.dumps(outbox))
            self.recorder.raw("fake_adapter_outbox", outbox)
            self.recorder.event("adapter", "effect", **self.fence(row), receipt_id=receipt_id, effect_kind="im_send", count=1)
        state["finished"] = True
        return row

    def _wait_stop(self, initial, target, session, *, exit_required):
        """按最初受理的身份查询。投递确认与四证收口分开，先保留真实首回包。"""
        assert isinstance(target, str) and target, initial
        op, _, _, _ = _stop_receipt(initial, target)
        route = "/control-status/" + op
        headers = {**self.gateway.headers(), "X-Conversation-Id": session}
        bound = False

        def proven(row):
            nonlocal bound
            _, bound, state, convergence = _stop_receipt(row, target, operation_id=op, bound=bound)
            if (bound and state in {"stop_convergence_pending", "completed"}
                    and row["ok"] and convergence.get("manifest_complete") is True
                    and convergence.get("proofs", {}).get("cancel_delivered") is True
                    and not (exit_required and state != "completed")):
                assert row.get("delivery_status") == "accepted", row
                return row
            return None

        def read():
            code, row = json_request(self.gateway.base_url, route, headers=headers, timeout=self.bounds["condition_seconds"])
            self.stop_observations.raw("control_status", {"path": route, "status": code, "body": row})
            assert code == 200, row
            return proven(row)

        return proven(initial) or wait_until(read, self.bounds["condition_seconds"], self.bounds["poll_seconds"])

    # LLM: Stop and new enter the same persistent control service used by clients.
    # 函数用途: Execute a typed control and retain acknowledgement separately from exit proof.
    def control(self, step):
        session = step.get("session", "main")
        stop_target = self.aliases[step["target"]] if step["action"] == "stop" else None
        hold_turn = step.get("hold_original_turn_lock", False)
        transition = nullcontext()
        if hold_turn:
            from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition

            assert step["action"] == "stop"
            transition = gateway_turn_transition(self.gateway.paths(), self.aliases[step["target"]])
        with transition:
            result = self.call("/control", {"command": "/" + step["action"], "conversation_id": session,
                "metadata": {"message_id": step["ref"]}}, session=session, stop_target=stop_target)
        if hold_turn:
            # 704: the frozen original turn is bound from the first receipt; held lock only keeps it undelivered.
            assert (result.get("control_state"), result.get("delivery_status"), result.get("request_id")) == (
                "prepared", "unknown", stop_target), result
        if stop_target is not None:
            row = self.observe_start(stop_target)
            delivered = self._wait_stop(result, stop_target, session, exit_required=False)
            self.requests[stop_target]["stop"] = (delivered, session, self.fence(row))
            self.recorder.event("client", "stop_ack", **self.fence(row), receipt_id=result.get("receipt_id"))
        if step["action"] == "new":
            assert result.get("ok") and result.get("delivery_status") == "accepted", result
            self.recorder.event("client", "new_session", thread_id=result.get("details", {}).get("thread_id"),
                predecessor_thread_id=result.get("details", {}).get("predecessor_thread_id"), receipt_id=result.get("receipt_id"))

    # LLM: Approval input reuses the real request binding and public file bridge; no policy gate is replaced.
    # 函数用途: Approve exactly the tool call actually published by this isolated Gateway.
    def approve(self, step):
        from agent_py_agent.agent.contracts.tool_approval import (
            ToolApprovalDecision,
            ToolApprovalRequest,
        )
        from agent_py_agent.agent.gateway_parts.permission_bridge import (
            write_gateway_permission_decision,
        )
        request_id = self.aliases[step["target"]]
        paths = self.gateway.paths()
        chunk = paths.processing / f"{request_id}.chunks.jsonl"

        # LLM: Only a complete permission_requested frame from this exact request can authorize the decision.
        # 函数用途: Read the real pending permission from its live chunk stream.
        def pending():
            terminal = self.payload(request_id, terminal=True)
            if terminal is not None:
                raise AssertionError(f"tool completed without publishing approval: {terminal.get('terminal_response', {}).get('channel_delivery')}")
            if not kept_exists(chunk):
                return None
            for line in kept_text(chunk).splitlines():
                row = json.loads(line)
                if row.get("kind") == "permission_requested":
                    return ToolApprovalRequest.from_mapping(row["permission"])
            return None
        permission = wait_until(pending, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        row = self.observe_start(request_id)
        self.recorder.raw("approval_requested", permission.to_dict())
        self.recorder.event("approval", "approval_requested", **self.fence(row),
            receipt_id=permission.permission_id, tool_name=permission.tool_name,
            operation_id=permission.binding["operation_id"], round=permission.round, call_index=permission.call_index)
        decision = ToolApprovalDecision(permission.permission_id, step["decision"])
        decision_path = write_gateway_permission_decision(chunk, permission, decision)
        self.recorder.raw("approval_decision", kept_json(decision_path))
        self.recorder.event("approval", "effect", **self.fence(row), receipt_id=permission.permission_id,
            operation_id=permission.binding["operation_id"], decision=decision.decision,
            effect_kind="approval_decision", count=1)

    def _wait_finished_children(self, request_id):
        from agent_py_agent.agent.subagents.services.agent_run_state import read_agent_state_payload
        from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token

        gateway_pid = self.gateway.proc.pid
        gateway_birth = capture_process_birth_token(gateway_pid)

        # LLM: The bounded fixture home contains only this scenario's tasks; canonical locators are resolved by production code.
        # 函数用途: Find the real child task and wait for its terminal state.
        def terminal_children():
            rows = {}
            for path in self.gateway.home.rglob("task.json"):
                data = read_agent_state_payload(path)
                if data.get("parent_id") == data.get("root_id") == request_id:
                    rows[data["id"]] = data
            # canonical已DONE时，worker仍可能在提交runner-session/投影；下一ask不能抢进这个收口窗口。
            closed = rows and all(str(row.get("status", "")).upper() in {"DONE", "FAILED", "CANCELLED"}
                                  and (_child_worker_exited(row) or _in_process_child_lease_finished(
                                      row, gateway_pid=gateway_pid, gateway_birth_token=gateway_birth,
                                  )) for row in rows.values())
            return list(rows.values()) if closed else None
        children = wait_until(terminal_children, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        assert len(children) == 1, children
        return children

    @contextmanager
    def _parent_closeout_after_committed_child(self, request_id, phase):
        """健康场景的父模型答复只在原孩子的规范索引提交后释放。"""
        from agent_py_agent.agent.common.json_io import locked_json_path
        from agent_py_agent.agent.subagents.services.persistence.run_index import (
            SubagentRunIndex,
            SubagentRunIndexUnavailable,
        )
        from agent_py_agent.agent.subagents.services.persistence.service import (
            _canonical_state_guard_path,
            load_subagent_task,
        )

        def provider_held():
            with self.provider.condition:
                return any(row.get("gate_name") == phase and row.get("waiting") for row in self.provider.records)

        wait_until(provider_held, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        assert self.gateway.child_dispatch_release is not None
        [index_path] = self.gateway.home.rglob(SubagentRunIndex.filename)
        index = SubagentRunIndex(index_path.parent, read_only=True)

        with ExitStack() as guard:
            def ready():
                try:
                    selected, pending = index.request_ids_with_pending((request_id,), "", None)
                    if pending or len(selected) != 1:
                        return False
                    child = load_subagent_task(index.workspace, selected[0])
                    assert child.id == selected[0] and child.parent_id == child.root_id == request_id, child
                    with ExitStack() as held:
                        held.enter_context(locked_json_path(_canonical_state_guard_path(index.workspace, child), blocking=False))
                        if index.request_ids_with_pending((request_id,), "", None) != (selected, []):
                            return False
                        guard.enter_context(held.pop_all())
                except (BlockingIOError, SubagentRunIndexUnavailable):
                    return False
                return True

            # 只钉住原孩子的写者，避免读完已提交索引后恰好撞上下一个心跳提交。
            wait_until(ready, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            assert self.payload(request_id, terminal=True) is None and provider_held()
            self.provider.release_phase(phase)
            yield
        self.gateway.child_dispatch_release.touch(exist_ok=False)

    # LLM: Child status comes from canonical task-local storage, not from a tool's accepted response.
    # 函数用途: Wait for the actual spawned child to close and record its durable terminal result.
    def wait_children(self, step):
        request_id = self.aliases[step["target"]]
        children = self._wait_finished_children(request_id)
        row = self.wait_terminal_payload(request_id)
        for child in children:
            assert str(child["status"]).upper() == "DONE", child
            self.recorder.raw("subagent_terminal", child)
            self.recorder.event("subagent", "effect", **self.fence(row), child_id=child["id"],
                state=str(child["status"]).lower(), effect_kind="subagent_closeout", count=1)

    # LLM: The marker is written by the actual shell tool process before its blocking wait.
    # 函数用途: Bind the shell readiness marker to its real PID, without inferring readiness from launch.
    def wait_process_ready(self, step):
        marker = self.gateway.home / "owners" / "local" / "main" / "process-ready"
        request_id = self.aliases[step["target"]]
        # LLM: File creation can precede its first complete write; an empty marker is not readiness.
        # 函数用途: Read only a complete PID produced by the actual tool process.
        def marker_pid():
            value = marker.read_text().strip() if marker.exists() else ""
            if value.isdecimal():
                pid = int(value)
                if sys.platform.startswith("linux"):
                    return _linux_marker_host_pid(self.gateway.proc.pid, pid, marker)
                return pid
            terminal = self.payload(request_id, terminal=True)
            assert terminal is None, f"shell exited before readiness marker: {terminal}"
            assert self.gateway.proc.poll() is None, "Gateway exited before shell readiness"
            return None
        pid = wait_until(marker_pid, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        os.kill(pid, 0)
        self.requests[request_id]["shell_pid"] = pid
        self.observe_start(request_id)

    # LLM: A missing exact PID is process exit evidence; permission errors remain failures.
    # 函数用途: Confirm that the real shell process exited after stop rather than treating its ACK as exit.
    def prove_process_exit(self, step):
        request_id = self.aliases[step["target"]]
        if self.requests[request_id].get("shell_exit_proved"):
            return
        pid = self.requests[request_id]["shell_pid"]

        # LLM: ESRCH is the only successful absence observation; a live or inaccessible process is not exit proof.
        # 函数用途: Test the exact process identity recorded by the shell readiness marker.
        def gone():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False
        wait_until(gone, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        self.recorder.event("process", "shell_exit_proof", **self.fence(self.wait_terminal_payload(request_id)),
                            confirmed=True, proof_kind="exact_pid_absent", pid=pid)
        self.requests[request_id]["shell_exit_proved"] = True

    # LLM: Restart proves the old foreground subprocess exited before a replacement can execute.
    # 函数用途: Restart the same isolated Gateway home and record the real process-exit boundary.
    def restart(self, step):
        request_id = self.aliases[step["target"]]
        row = self.observe_start(request_id)
        boundary = step.get("boundary")
        if boundary == "before_provider_post":
            self._stop_before_provider_post(row)
            self.requests[request_id]["restart_before_provider_post"] = True
        elif boundary in (None, "after_provider_post"):
            self._stop_after_provider_post(request_id, require_checkpoint=boundary is not None)
        else:
            raise AssertionError(f"unsupported restart boundary: {boundary}")
        assert self.gateway.proc.poll() is not None
        edge = self.recorder.event("process", "exit_proof", **self.fence(row), confirmed=True, proof_kind="subprocess_wait")
        self.last_stopped = {**self.fence(row), "edge": edge}
        self.gateway.start()
        # 未启动任何变更型工具的模型等待由恢复安全重排（requeue）；否则原围栏保持 uncertain，不重放。
        if boundary == "after_provider_post" and not step.get("requeue"):
            terminal = self.wait_terminal_payload(request_id)
            assert self.fence(terminal) == self.fence(row)
            assert terminal["terminal_response"]["error_code"] == "ACTIVE_TURN_OUTCOME_UNCERTAIN"
            paths = self.gateway.paths()
            wait_until(lambda: not any(kept_exists(base / f"{request_id}.json")
                                      for base in (paths.processing, paths.inbox)),
                       self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            assert sum(not record["is_probe"] for record in self.provider.records) == (
                self.requests[request_id]["provider_count_before"] + self.requests[request_id]["provider_calls"]
            )
            return

        self.requests[request_id]["started"] = False
        if boundary is None:
            def replacement_claim():
                candidate = self.payload(request_id)
                return (candidate and candidate.get("execution_attempt_id") not in {None, "", row["execution_attempt_id"]}
                        and candidate.get("lease_epoch", 0) > row["lease_epoch"])

            wait_until(replacement_claim, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
            self.observe_start(request_id)
            return

        # 旧进程必须已经退出。真正的替代业务调用可能在一个只做历史准备的运输代次之后出现。
        # 模型 POST 之后重排时，原请求已发出的调用不计为替代调用。
        prior = self.requests[request_id]["provider_count_before"] + (
            self.requests[request_id]["provider_calls"] if boundary == "after_provider_post" else 0)

        def replacement_claim():
            terminal = self.payload(request_id, terminal=True)
            assert terminal is None, terminal
            with self.provider.condition:
                calls = [record for record in self.provider.records if not record["is_probe"]]
                before = prior
                if len(calls) == before:
                    return None
                assert len(calls) == before + 1
                if not calls[-1].get("waiting"):
                    return None
                candidate = self.payload(request_id)
                assert candidate and candidate["id"] == request_id and candidate["status"] == "processing"
                assert candidate["conversation_claim"]["thread_id"] == row["conversation_claim"]["thread_id"]
                assert candidate["execution_attempt_id"] != row["execution_attempt_id"]
                assert candidate["lease_epoch"] > row["lease_epoch"]
                return calls[-1]["gate_name"]

        try:
            gate_name = wait_until(replacement_claim, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        except AssertionError as failure:
            # 缺少 POST 时保留原回队、认领和 provider 的分段证据，不改变等待或证明条件。
            files = {}
            paths = self.gateway.paths()
            for name in ("inbox", "processing", "terminal"):
                path = getattr(paths, name) / f"{request_id}.json"
                try:
                    current = kept_json(path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as error:
                    files[name] = {"read_error": type(error).__name__}
                else:
                    if not isinstance(current, dict):
                        files[name] = {"read_error": "invalid_request_json_shape", "actual_type": type(current).__name__}
                        continue
                    files[name] = {key: current[key] for key in (
                        "status", "execution_attempt_id", "lease_epoch", "conversation_claim", "active_turn_recovery",
                        "not_before_at", "request_stage_timing", "model_wait_closeout",
                    ) if key in current}
            before = prior
            with self.provider.condition:
                calls = [record for record in self.provider.records if not record["is_probe"]]
                observed = [{key: row.get(key) for key in ("turn", "gate_name", "waiting", "body_hash")}
                            for row in calls[before:]]
            evidence = {
                "original": self.fence(row), "replacement_gateway_pid": self.gateway.proc.pid,
                "request_files": files, "prior_provider_count": before, "provider_calls": observed,
            }
            summary = {"replacement_gateway_pid": evidence["replacement_gateway_pid"],
                       "request_files": {name: {key: value for key, value in state.items() if key in (
                           "status", "execution_attempt_id", "lease_epoch", "not_before_at", "read_error", "actual_type",
                       )} for name, state in files.items()},
                       "provider_count": len(calls), "prior_provider_count": before,
                       "provider_calls": [{key: row[key] for key in ("turn", "gate_name", "waiting")} for row in observed]}
            try:
                self.recorder.raw("restart_replacement_unproven", evidence)
            except OSError as error:
                summary["raw_write_error"] = type(error).__name__
            raise AssertionError(f"replacement provider POST unproven: {json.dumps(summary, sort_keys=True)}") from failure
        self.observe_start(request_id)
        self.provider.release_phase(gate_name)

    def _stop_before_provider_post(self, row):
        path = self.gateway.before_model_post
        assert path is not None

        def ready():
            try:
                return json.loads(path.read_bytes())
            except (FileNotFoundError, json.JSONDecodeError):
                return None

        marker = wait_until(ready, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        request_id = row["id"]
        assert marker == {"pid": self.gateway.proc.pid, "request_id": request_id,
                          "execution_attempt_id": row["execution_attempt_id"], "lease_epoch": row["lease_epoch"]}
        current = self.payload(request_id)
        assert self.fence(current) == self.fence(row) and "model_wait_closeout" not in current
        before = self.requests[request_id]["provider_count_before"]
        with self.provider.condition:
            assert sum(not record["is_probe"] for record in self.provider.records) == before
            os.killpg(self.gateway.proc.pid, signal.SIGKILL)
            self.gateway.proc.wait(timeout=self.bounds["teardown_seconds"])
            assert sum(not record["is_probe"] for record in self.provider.records) == before
        self.recorder.raw("pre_provider_post_exit", marker)

    def _stop_after_provider_post(self, request_id, *, require_checkpoint):
        turn = self.requests[request_id]["provider_turn"]

        def blocked():
            with self.provider.condition:
                return self.provider.records[turn].get("waiting") is True

        wait_until(blocked, self.bounds["condition_seconds"], self.bounds["poll_seconds"])
        with self.provider.condition:
            record = self.provider.records[turn]
            if require_checkpoint:
                row = self.payload(request_id)
                marker = row.get("model_wait_closeout") or {}
                assert marker.get("phase") == "prepared" and marker["execution_attempt_id"] == row["execution_attempt_id"]
            assert record.get("waiting") and not self.provider.phase_gate(record["gate_name"]).is_set()
            os.killpg(self.gateway.proc.pid, signal.SIGKILL)
            self.gateway.proc.wait(timeout=self.bounds["teardown_seconds"])
        self.provider.release_phase(record["gate_name"])

    # LLM: Conditions are observable HTTP/files/provider facts; no scenario step is a fixed sleep.
    # 函数用途: Execute the scenario and return its normalized, invariant-ready trace.
    def run(self):
        self.provider.start()
        try:
            before_model_post = [step["target"] for step in self.scenario["steps"]
                                 if step.get("boundary") == "before_provider_post"]
            assert len(before_model_post) <= 1
            self.gateway = ReplayGatewayProcess(self.root / "gateway", self.provider, self.bounds,
                                                self.scenario.get("config", {}),
                                                before_model_post_alias=before_model_post[0] if before_model_post else "",
                                                hold_background_main=self.scenario.get("hold_background_main", False),
                                                hold_child_dispatch=any(step.get("release_provider_after_child")
                                                                        for step in self.scenario["steps"]))
            self.recorder.gateway_origin = self.gateway.base_url
            self.provider.replacements = {"OWNER_HOME": str(self.gateway.home / "owners" / "local" / "main"),
                                          "PYTHON": _shell_python()}
            from agent_py_agent.agent.user_space.approval_mode import (
                execute_approval_mode_operation,
            )
            from agent_py_agent.agent.user_space.home_layout import home_paths
            from agent_py_agent.agent.user_space.owner_resolver import (
                OwnerIdentity,
                home_paths_with_owner,
                resolve_owner_home,
            )
            home = home_paths_with_owner(home_paths(self.gateway.home), resolve_owner_home(self.gateway.home, OwnerIdentity.local_main()))
            execute_approval_mode_operation(home, "set", "ask" if self.scenario.get("interactive_approvals") else "auto")
            try:
                self.gateway.start()
                for step in self.scenario["steps"]:
                    action = step["action"]
                    if action == "ask":
                        self.ask(step)
                    elif action in {"stop", "new"}:
                        self.control(step)
                    elif action == "steer":
                        result = self.call("/ask", {"prompt": step["text"], "conversation_id": step.get("session", "main"),
                            "metadata": {"message_id": step["ref"]}})
                        assert result.get("disposition") == "active_turn_input", result
                        target = result["target_turn_id"]
                        assert target in self.requests and not self.requests[target]["finished"], result
                        self.requests[target].setdefault("steer_inputs", []).append(result["request_id"])
                    elif action == "release_provider":
                        self.provider.release_phase(step.get("phase", "default"))
                    elif action == "wait_terminal":
                        self.complete(step["target"], cancelled=step.get("cancelled", False),
                                      uncertain=step.get("uncertain", False))
                    elif action == "approve":
                        self.approve(step)
                    elif action == "wait_children":
                        self.wait_children(step)
                    elif action == "wait_process_ready":
                        self.wait_process_ready(step)
                    elif action == "prove_process_exit":
                        self.prove_process_exit(step)
                    elif action == "restart":
                        self.restart(step)
                    else:
                        raise AssertionError(f"unsupported scenario action: {action}")
                assert all(state["finished"] for state in self.requests.values())
                trace = self.recorder.finish()
                result = normalize(trace)
                (self.root / "evidence" / "trace.normalized.json").write_text(json.dumps(result, indent=2) + "\n")
                return result
            finally:
                self.provider.release.set()
                self.gateway.close()
        finally:
            self.provider.close()


# LLM: This public fixture entry point never changes expected baselines.
# 函数用途: Run one scenario against a fresh real Gateway process.
def replay(root, scenario, fixture_parameters):
    return Replayer(root, scenario, fixture_parameters).run()
