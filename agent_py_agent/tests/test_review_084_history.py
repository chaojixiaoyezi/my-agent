import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from agent_py_agent.agent import gateway_model_observation as observation
from agent_py_agent.agent.conversation.background_history import BackgroundTurnHistory
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    _process_gateway_requests,
    gateway_paths,
    request_execution,
    submit_gateway_ask,
)
from agent_py_agent.agent.gateway_parts.client_service import (
    read_gateway_client_history,
    read_gateway_client_history_from_store,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
from agent_py_agent.agent.gateway_parts.request_history import GatewayAssistantTurn
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
    read_gateway_terminal_response_file,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.tests.kept_helpers import kept_json


def _owned_agent(tmp_path, channel):
    user = "local-agent" if channel == "chat" else "review-synthetic"
    owner = {} if channel == "chat" else dict(
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=user,
    )
    agent = SimpleAgent(
        AgentConfig(
            my_agent_home=str(tmp_path / "home"), model_backend="echo", model_name="ReviewEcho",
            prompt_files=[], enable_tools=False, stream_enabled=False, **owner,
        ),
        tmp_path / "workspace",
    )
    assert agent.config.gateway_per_user_owner_scoping is True
    thread = agent.conversation_store.threads.get_or_create({
        "canonical_user_id": user, "channel": channel,
        "channel_conversation_id": "review-714", "channel_user_id": user,
    })
    profile = str(uuid4())
    execute_model_profile_operation(agent, "add", {
        "profile_id": profile,
        "profile": {"transport": "offline", "model_backend": "echo", "model_name": "ReviewEcho",
                    "model_context_window_tokens": 250_000},
    })
    execute_model_profile_operation(agent, "select", {"profile_id": profile}, thread_id=thread.thread_id)
    return agent, thread.thread_id, user


def _dispatch(tmp_path, monkeypatch, *, stop_at_final_observation=False, channel="chat"):
    agent, thread_id, user = _owned_agent(tmp_path, channel)
    paths = gateway_paths(agent)
    seen = []
    armed = False

    def unavailable(_self, _agent):
        seen.append("before-probe")
        raise observation.ForegroundSupplyUnavailable("本轮服务稍后可用。")

    monkeypatch.setattr(observation.ForegroundSupply, "before_probe", unavailable)
    if stop_at_final_observation:
        original_observe = request_execution._project_observed_gateway_run_facts
        original_snapshot = request_execution._original_execution_snapshot

        def observe(response, writer):
            nonlocal armed
            original_observe(response, writer)
            if response.get("turn_end_reason") == "unfinished":
                armed = True

        def same_request_stopped(context):
            current = original_snapshot(context)
            if armed and context["request_id"] == request_id:
                assert current.get("id") == request_id
                seen.append("final-same-owner-stop-fact")
                return {**current, "cancel_requested": True}
            return current

        monkeypatch.setattr(request_execution, "_project_observed_gateway_run_facts", observe)
        monkeypatch.setattr(request_execution, "_original_execution_snapshot", same_request_stopped)

    request_id, _, response_path = submit_gateway_ask(paths, params=GatewayAskParams(
        prompt="请确认当前进度。", chat_session_id="review-714", rich_transcript=True, save=False, agent=agent,
        channel=channel, channel_user_id=user, canonical_user_id=user,
    ))
    assert _process_gateway_requests(agent, paths) == 1
    assert _process_gateway_requests(agent, paths) == 0
    assert seen == (["before-probe", "final-same-owner-stop-fact"] if stop_at_final_observation else ["before-probe"])
    canonical = paths.terminal / f"{request_id}.json"
    report = read_gateway_terminal_envelope_report(canonical, request_id=request_id)
    assert report.load_error is None
    raw = read_gateway_terminal_response_file(canonical, request_id=request_id, require_exists=True)
    return agent, thread_id, report.payload, raw, kept_json(response_path)


def _local_history(agent, channel="chat"):
    user = "local-agent" if channel == "chat" else "review-synthetic"
    scope = GatewayControlScope(user_id=user, channel=channel, conversation_id="review-714")
    replay = read_gateway_client_history(agent, scope=scope, max_turns=10)
    assert replay.ok is True
    return [ev["payload"] for ev in replay.display_events
            if ev.get("payload", {}).get("source_kind") == "turn_timing"]


def test_nonstopped_quota_history_reads_in_exact_1208_tree(tmp_path, monkeypatch):
    agent, thread_id, envelope, raw, _ = _dispatch(tmp_path, monkeypatch)
    timings = _local_history(agent)
    assert [(row["title"], row["display"]["status"]) for row in timings] == [("回合结束", "unfinished")]
    assert envelope["status_phase"] == _public_result(raw)["status_phase"] == "unfinished"

    export_env = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT")
    if not export_env:
        from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

        with FrozenReaders() as frozen:
            old, old_env_map = frozen._tree("155d6e71a514093a82a6c9c988487b53176a606f")
            run_env = {**old_env_map, "PYTHONPATH": str(old)}
            _verify_1208_replay(tmp_path, agent, thread_id, old, run_env)
            return

    old = Path(export_env).resolve(strict=True)
    run_env = {key: os.environ[key] for key in ("PATH", "HOME", "MY_AGENT_HOME", "TMPDIR") if key in os.environ} | {
        "PYTHONPATH": str(old),
    }
    _verify_1208_replay(tmp_path, agent, thread_id, old, run_env)


def _verify_1208_replay(tmp_path, agent, thread_id, old, run_env):
    script = """
import json
import sys
from pathlib import Path
from agent_py_agent.agent.conversation import store as stores
from agent_py_agent.agent.conversation.history_display import conversation_history_display_events
from agent_py_agent.agent.turn_end import normalize_turn_end_reason
assert Path(stores.__file__).is_relative_to(Path(sys.argv[3]))
store = stores.ConversationStore(Path(sys.argv[1]), initialize=False)
page = store.messages.history_page_report(sys.argv[2], limit=32)
assert not page.errors, page.errors
events = conversation_history_display_events(page.rows)
print(json.dumps({
    'timing': [[x['payload']['title'], x['payload']['display']['status']]
               for x in events if x.get('payload', {}).get('source_kind') == 'turn_timing'],
    'typed': [normalize_turn_end_reason(r.metadata.get('turn_end_reason')) for r in page.rows if r.role == 'assistant'],
}, ensure_ascii=False))
"""
    actual = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", script, str(agent.conversation_store.storage.root),
         thread_id, str(old)],
        cwd=tmp_path,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert actual.returncode == 0, actual.stderr
    got = json.loads(actual.stdout.splitlines()[-1])
    assert got == {"timing": [["回合结束", "unfinished"]], "typed": [""]}


def test_quota_terminal_raw_and_public_projections_agree(tmp_path, monkeypatch):
    _, _, envelope, raw, transport = _dispatch(tmp_path, monkeypatch)
    assert raw["turn_end_reason"] == "unfinished"
    assert _public_result(raw)["status_phase"] == "unfinished"
    addrs = (envelope["status_phase"], raw["status_phase"], transport["status_phase"])
    assert addrs == ("unfinished", "unfinished", "unfinished"), (
        f"outer={addrs[0]} canonical_response={addrs[1]} response_file={addrs[2]} "
        f'public={_public_result(raw)["status_phase"]}'
    )


def test_same_owner_stop_after_foreground_outage_wins_over_unfinished(tmp_path, monkeypatch):
    _, _, envelope, raw, transport = _dispatch(tmp_path, monkeypatch, stop_at_final_observation=True)
    assert raw["status"] == "interrupted" and raw["error_code"] == "INTERRUPTED" and not raw["response"]
    assert raw["status_phase"] == transport["status_phase"] == "interrupted"
    assert envelope["status_phase"] == "interrupted", (
        f'canonical_stop={raw["status"]}/{raw["error_code"]} nested={raw["status_phase"]} '
        f'outer={envelope["status_phase"]}/{envelope["status_message"]} public={_public_result(raw)["status_phase"]}'
    )


def test_scoped_feishu_owner_uses_same_foreground_history_projection(tmp_path, monkeypatch):
    agent, _, envelope, raw, _ = _dispatch(tmp_path, monkeypatch, channel="feishu")
    assert agent.home_paths.owner_provider == "feishu" and agent.home_paths.owner_id == "providers/feishu/users/review-synthetic"
    assert envelope["status_phase"] == _public_result(raw)["status_phase"] == "unfinished"
    assert [(v["title"], v["display"]["status"]) for v in _local_history(agent, "feishu")] == [
        ("回合结束", "unfinished"),
    ]


def test_existing_integ_history_is_not_changed_during_read_only_replay(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.gateway_parts import request_history

    with monkeypatch.context() as legacy_mp:
        legacy_mp.setattr(request_history, "is_gateway_turn_unfinished", lambda **_kw: False)
        agent, _, _, result, _ = _dispatch(tmp_path / "legacy", legacy_mp)
        assert result["runtime_status"] == "unfinished"
        root = agent.conversation_store.storage.root

    store = ConversationStore(root, initialize=False)
    replay = read_gateway_client_history_from_store(
        store,
        scope=GatewayControlScope(user_id="local-agent", channel="chat", conversation_id="review-714"),
        max_turns=10,
    )
    assert replay.ok is True and not replay.load_errors
    timings = [ev["payload"] for ev in replay.display_events
               if ev.get("payload", {}).get("source_kind") == "turn_timing"]
    assert [(row["title"], row["display"]["status"]) for row in timings] == [("回合完成", "completed")]
