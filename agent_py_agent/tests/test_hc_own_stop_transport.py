"""仅普通本人 /ask → /btw → /stop → /new 的真实回环客户端。"""
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
    _FREE,
    _HELD,
    _OWNER_READY_PROMPT,
    _REPLY,
    _START_SECONDS,
    _WAIT_SECONDS,
    _agent,
    _pause_native_unwind,
    _provider,
    _serve_gateway,
    _until,
)

OWNER = "wire-a"


def _control(client, command, message_id, *, target=None):
    metadata = {"message_id": message_id}
    if target:
        metadata["expected_turn_id"] = target
    code, receipt = client.request(OWNER, "POST", "/control", {
        "command": command, "conversation_id": OWNER, "metadata": metadata,
    }, timeout=18)
    assert code in (200, 202) and receipt.get("ok") is True, (code, receipt)
    return receipt


def _status(client, operation, *, accept, observations, target):
    status, receipt = client.control_status(OWNER, operation)
    convergence = receipt.get("details", {}).get("convergence", {})
    pending = next((item["missing"] for item in convergence.get("pending", ())
                    if item.get("kind") == "request" and item.get("id") == target), [])
    state = receipt.get("control_state")
    observation = (status, state, receipt.get("delivery_status"), pending, receipt.get("error_code"))
    if not observations or observation != observations[-1]:
        observations.append(observation)
    return receipt if status == 200 and state in accept else None


@pytest.mark.parametrize("hold_local_unwind", [False, True], ids=["endpoint-held", "physical-unwind-held"])
def test_stop_state_reports_proofs_for_own_real_wire_turn(tmp_path, monkeypatch, hold_local_unwind):
    private_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(private_home))
    monkeypatch.setenv("MY_AGENT_HOME", str(private_home))
    with _provider(tmp_path) as (local_endpoint, model):
        address = urlsplit(local_endpoint)
        assert address.hostname == "127.0.0.1" and address.port not in (0, 8420)
        if hold_local_unwind:
            _pause_native_unwind(monkeypatch, model)
        agent = _agent(tmp_path, local_endpoint, setup_profiles=False)
        owner = resolve_owner_home(agent.home_paths.root, OwnerIdentity.provider_user("feishu", OWNER))
        host = SimpleNamespace(config=agent.config, home_paths=home_paths_with_owner(agent.home_paths, owner))
        profile_id = str(uuid4())
        profile = {"model_backend": "openai_compatible", "model_name": f"wire-local-{OWNER}",
                   "api_base": local_endpoint, "api_key": "loopback-test-sentinel", "capability": "agentic"}
        assert execute_model_profile_operation(host, "add", {"profile_id": profile_id, "profile": profile})["ok"]
        assert execute_model_profile_operation(host, "set_default", {"profile_id": profile_id})["ok"]
        with _serve_gateway(agent, tmp_path) as client:
            assert client.port not in (0, 8420)
            try:
                ready = client.ask(OWNER, _OWNER_READY_PROMPT, timeout=30)
                first = client.wait_result(OWNER, ready)
                assert first["status"] == "done" and _REPLY in first["response"], first
                model.fixture_ready()

                turn = client.ask(OWNER, _HELD, timeout=18)
                assert model.entered.wait(_START_SECONDS)
                original = client.processing(turn)
                thread = original["conversation_claim"]["thread_id"]
                steer = _control(client, "/btw 请保留这一条正常插话", "ordinary-steer-734", target=turn)
                if steer.get("control_state") != "completed":
                    steer = _until(lambda: _status(client, steer["operation_id"], accept={"completed"},
                                                    observations=[], target=turn), "单户插话")
                dedupe_key = steer["guidance_dedupe_key"]
                replay = "steer-replay-" + hashlib.sha256(
                    f"steer_closeout_replay|{thread}|{dedupe_key}".encode(),
                ).hexdigest()[:24]

                stop = _control(client, "/stop", "ordinary-stop-734", target=turn)
                operation = stop["operation_id"]
                if hold_local_unwind:
                    # 本机真实 transport 已返回，但是原调用还没退出。远端 handler 不作为物理证明。
                    model.release_endpoint("allow_real_transport_to_return")
                    assert model.unwind_entered.wait(_WAIT_SECONDS)
                observations = []
                accept = {"stop_convergence_pending", "completed", "physical_exit_unconfirmed"}
                observed = _until(lambda: _status(client, operation, accept=accept, observations=observations,
                                                  target=turn), "真实停止阶段", seconds=5)
                print("734 CONTROL " + json.dumps({
                    "local_unwind_held": hold_local_unwind, "stop_post": stop["control_state"],
                    "provider_at_first_observation_finished": model.finished.is_set(),
                    "observations": observations,
                }, ensure_ascii=False), flush=True)
                if hold_local_unwind:
                    assert observed["control_state"] == "stop_convergence_pending", observations
                    assert "physical_exit" in observations[-1][3], observations
                else:
                    assert observed["control_state"] in {"stop_convergence_pending", "completed"}, observations
                model.allow_followup.set()
                model.release_endpoint("normal_response_release")
                model.release_unwind.set()
                settled = _until(lambda: _status(client, operation, accept={"completed"}, observations=observations,
                                                 target=turn), "真实四证收敛")
                proofs = settled["details"]["convergence"]["proofs"]
                assert set(proofs) == {"cancel_delivered", "physical_exit", "terminal_committed", "capacity_released"}
                assert all(value is True for value in proofs.values())
                assert client.wait_result(OWNER, turn)["status"] == "interrupted"
                replayed = client.wait_result(OWNER, replay)
                assert replayed.get("kind") == "steer_closeout_replay" and replayed["ok"]
                reset = _control(client, "/new", "ordinary-new-734")
                if reset.get("control_state") != "completed":
                    reset = _until(lambda: _status(client, reset["operation_id"], accept={"completed"},
                                                    observations=[], target=turn), "新线程")
                assert reset["details"]["binding_confirmed"] and reset["details"]["thread_id"] != thread
                next_turn = client.ask(OWNER, _FREE, timeout=18)
                assert client.wait_result(OWNER, next_turn)["ok"]
                next_record = json.loads((client.paths.terminal / f"{next_turn}.json").read_bytes())
                assert next_record["conversation_claim"]["thread_id"] == reset["details"]["thread_id"]
                print("734 CONTROL FINAL " + json.dumps({
                    "observations": observations, "stop_proofs": proofs,
                    "old_turn": "interrupted", "same_owner_steer_replay": "ok", "new_thread": "ok",
                }, ensure_ascii=False), flush=True)
            finally:
                model.allow_followup.set()
                model.release_endpoint("own_test_cleanup")
                model.release_unwind.set()
