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


def test_steer_closeout_and_new_thread_continue_through_http(tmp_path, monkeypatch):
    owner = "wire-a"
    initializing = monotonic()
    with _gateway(tmp_path, monkeypatch) as (client, backend):
        print(json.dumps({"stage": "gateway_and_profiles_ready", "seconds": monotonic() - initializing}))
        turn = client.ask(owner, _HELD, timeout=18)
        assert backend.entered.wait(_START_SECONDS)
        started = monotonic()
        code, steer = client.request(owner, "POST", "/control", {
            "command": "/btw p2-original-steer",
            "conversation_id": owner,
            "metadata": {"message_id": "p2-steer", "expected_turn_id": turn},
        }, timeout=18)
        elapsed = monotonic() - started
        print(json.dumps({"stage": "steer", "seconds": elapsed, "http": code}))
        assert elapsed <= 18
        assert code in (200, 202) and steer["ok"], (code, steer)
        original = client.processing(turn)
        thread = original["conversation_claim"]["thread_id"]
        dedupe_key = steer["guidance_dedupe_key"]
        assert dedupe_key
        replay_id = "steer-replay-" + hashlib.sha256(
            f"steer_closeout_replay|{thread}|{dedupe_key}".encode(),
        ).hexdigest()[:24]

        started = monotonic()
        code, stop = client.request(owner, "POST", "/control", {
            "command": "/stop",
            "conversation_id": owner,
            "metadata": {"message_id": "p2-stop", "expected_turn_id": turn},
        }, timeout=18)
        elapsed = monotonic() - started
        print(json.dumps({"stage": "stop", "seconds": elapsed, "http": code}))
        assert elapsed <= 18
        assert code in (200, 202) and stop["ok"], (code, stop)
        backend.allow_followup.set()
        backend.release_endpoint("p2-stop-accepted")
        result = client.wait_result(owner, turn)
        assert result["status"] == "interrupted", result

        replay = client.wait_result(owner, replay_id, seconds=_WAIT_SECONDS)
        assert replay["ok"] and replay.get("kind") == "steer_closeout_replay", replay
        assert client.request("wire-b", "GET", f"/result/{replay_id}")[0] in (403, 404)

        started = monotonic()
        code, new = client.request(owner, "POST", "/control", {
            "command": "/new",
            "conversation_id": owner,
            "metadata": {"message_id": "p2-new"},
        }, timeout=18)
        elapsed = monotonic() - started
        print(json.dumps({"stage": "new", "seconds": elapsed, "http": code}))
        assert elapsed <= 18
        assert code in (200, 202) and new["ok"] and new["details"]["binding_confirmed"], (code, new)
        assert new["details"]["thread_id"] != thread, new
        next_turn = client.ask(owner, _FREE, timeout=18)
        assert client.wait_result(owner, next_turn)["ok"]
        assert not client.processing(turn) and not client.processing(replay_id)
        ledger = client.paths.root / "input_receipts" / f"{replay_id}.json"
        _until(lambda: ledger.exists() and json.loads(ledger.read_bytes())["state"] == "consumed",
               "原重放入口回执")
