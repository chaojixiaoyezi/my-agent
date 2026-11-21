"""经真实 thin client 检查原插话重放与窗口接续。"""

import hashlib
import json
from time import monotonic

from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
    _FREE,
    _HELD,
    _START_SECONDS,
    _WAIT_SECONDS,
    _gateway,
    _until,
)



def _control(client, owner, command, message_id, *, expected_turn_id=None):
    start = monotonic()
    metadata = {"message_id": message_id}
    if expected_turn_id:
        metadata["expected_turn_id"] = expected_turn_id
    code, result = client.request(owner, "POST", "/control", {
        "command": command, "conversation_id": owner, "metadata": metadata,
    }, timeout=18)
    if code == 202 and result.get("control_state") != "completed":
        operation = result["operation_id"]

        def settled():
            remaining = 18 - (monotonic() - start)
            if remaining <= 0:
                return None
            status, observed = client.request(owner, "GET", f"/control-status/{operation}", timeout=remaining)
            return (status, observed) if observed.get("control_state") == "completed" else None

        code, result = _until(settled, message_id, seconds=max(0, 18 - (monotonic() - start)))
    elapsed = monotonic() - start
    print(json.dumps({"stage": message_id, "seconds": elapsed, "http": code}))
    assert elapsed <= 18
    assert code in (200, 202) and result["ok"], (code, result)
    return result

def test_steer_closeout_and_new_thread_continue_through_http(tmp_path, monkeypatch):
    owner = "wire-a"
    initializing = monotonic()
    with _gateway(tmp_path, monkeypatch) as (client, backend):
        print(json.dumps({"stage": "gateway_and_profiles_ready", "seconds": monotonic() - initializing}))
        turn = client.ask(owner, _HELD, timeout=18)
        assert backend.entered.wait(_START_SECONDS)
        steer = _control(client, owner, "/btw p2-original-steer", "p2-steer", expected_turn_id=turn)
        original = client.processing(turn)
        thread = original["conversation_claim"]["thread_id"]
        dedupe_key = steer["guidance_dedupe_key"]
        assert dedupe_key
        replay_id = "steer-replay-" + hashlib.sha256(
            f"steer_closeout_replay|{thread}|{dedupe_key}".encode(),
        ).hexdigest()[:24]

        _control(client, owner, "/stop", "p2-stop", expected_turn_id=turn)
        backend.allow_followup.set()
        backend.release_endpoint("p2-stop-accepted")
        result = client.wait_result(owner, turn)
        assert result["status"] == "interrupted", result

        replay = client.wait_result(owner, replay_id, seconds=_WAIT_SECONDS)
        assert replay["ok"] and replay.get("kind") == "steer_closeout_replay", replay
        assert client.request("wire-b", "GET", f"/result/{replay_id}")[0] in (403, 404)

        new = _control(client, owner, "/new", "p2-new")
        assert new["details"]["binding_confirmed"], new
        assert new["details"]["thread_id"] != thread, new
        next_turn = client.ask(owner, _FREE, timeout=18)
        assert client.wait_result(owner, next_turn)["ok"]
        assert not client.processing(turn) and not client.processing(replay_id)
        ledger = client.paths.root / "input_receipts" / f"{replay_id}.json"
        _until(lambda: ledger.exists() and json.loads(ledger.read_bytes())["state"] == "consumed",
               "原重放入口回执")
