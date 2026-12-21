"""同一暂存目录的每次脚本启动均消费原 owner 的实时出站上界。"""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.asset_evolution_replay import replay_evolution_candidate
from agent_py_agent.agent.capability.asset_promotion import (
    _stage_dir,
    _staging_network_args,
    bind_promotion_host,
    promote_verified_asset,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.agent.workflows import script_runner


@pytest.mark.parametrize("explicit_snapshot", [True, False])
@pytest.mark.parametrize("update", ["disabled", "invalid", "narrow", "widen", "queued_disabled", "queued_narrow"])
def test_next_staged_spawn_rechecks_original_owner(tmp_path, monkeypatch, explicit_snapshot, update):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    permissions = json.loads(owner.permissions_json.read_text(encoding="utf-8"))

    def set_network(enabled=True, allow=()):
        permissions["network"] = {
            "enabled": enabled,
            "egress": {"mode": "allowlist", "allow": list(allow)},
        }
        owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")

    first_allow = ["one.example", "two.example"] if update in {"narrow", "queued_narrow"} else ["one.example"]
    set_network(allow=first_allow)
    records, starts = [], []
    plan_original = script_runner.plan_sandbox_egress
    execute_original = script_runner._execute

    def plan(record, *, network_access):
        records.append(record)
        return plan_original(record, network_access=network_access)

    def execute(command, cwd, env, data, timeout, capture):
        starts.append(command)
        capture["started"] = True
        return 0, '{"value": 1}', '', '', {}

    monkeypatch.setattr(script_runner, "plan_sandbox_egress", plan)
    monkeypatch.setattr(script_runner, "_execute", execute)
    monkeypatch.setattr(script_runner, "_can_apply_sandbox", lambda *args, **kwargs: True)
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, "build_argv", lambda self, args: args)
    with bind_promotion_host(host):
        args = _staging_network_args(owner.home_dir) if explicit_snapshot else {}
        with _stage_dir(owner.home_dir, network_egress=args.get("network_egress")) as stage:
            descriptor = AssetDescriptor("fixture", "script", "fixture")
            ScriptStore(stage).save_script(descriptor, 'print(\'{"value": 1}\')\n')
            runner = script_runner.ScriptRunner(stage, use_sandbox=True, restrict_to_roots=True, **args)
            assert runner.run_script("fixture").ok
            assert tuple(records[0]["allow"]) == tuple(first_allow)
            if update in {"queued_disabled", "queued_narrow"}:
                @contextmanager
                def slot(**kwargs):
                    set_network(enabled=update != "queued_disabled", allow=["one.example"])
                    yield SimpleNamespace(state="inactive")

                def unexpected_spawn(*args, **kwargs):
                    pytest.fail("权限在准入等待期间变化时不允许使用旧计划启动")

                monkeypatch.setattr(script_runner, "_execute", execute_original)
                monkeypatch.setattr(
                    script_runner, "global_subprocess_admission", lambda: SimpleNamespace(slot=slot),
                )
                monkeypatch.setattr(script_runner.subprocess, "Popen", unexpected_spawn)
                with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                    runner.run_script("fixture")
                assert caught.value.effect_outcome == "not_started"
                assert caught.value.inner_code == (
                    "NETWORK_DISABLED" if update == "queued_disabled" else "OWNER_PERMISSIONS_CHANGED"
                )
                assert len(starts) == 1
                return
            if update == "disabled":
                set_network(enabled=False)
            elif update == "invalid":
                owner.permissions_json.write_text("{", encoding="utf-8")
            else:
                set_network(allow=["one.example"] if update == "narrow" else ["one.example", "two.example"])

            if update in {"disabled", "invalid"}:
                with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                    runner.run_script("fixture")
                assert caught.value.effect_outcome == "not_started"
                assert caught.value.inner_code == (
                    "NETWORK_DISABLED" if update == "disabled" else "OWNER_PERMISSIONS_INVALID"
                )
                assert len(starts) == len(records) == 1
            else:
                assert runner.run_script("fixture").ok
                assert len(starts) == len(records) == 2
                assert tuple(records[1]["allow"]) == ("one.example",)
                assert records[1]["owner_id"] == owner.owner_id


@pytest.mark.parametrize("entry", ["replay", "workflow"])
def test_staging_entry_stops_after_revocation_between_samples_or_steps(tmp_path, monkeypatch, entry):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    permissions = json.loads(owner.permissions_json.read_text(encoding="utf-8"))
    descriptor = AssetDescriptor("collect", "script", "collect", io_contract={"outputs": ["rows"]})
    code = 'print(\'{"rows": 3}\')\n'
    launches = []

    def execute(command, _cwd, _env, _data, _timeout, capture):
        launches.append(command)
        capture["started"] = True
        permissions["network"]["enabled"] = False
        owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")
        return 0, '{"rows": 3}', '', '', {}

    monkeypatch.setattr(script_runner, "_execute", execute)
    monkeypatch.setattr(script_runner, "_can_apply_sandbox", lambda *args, **kwargs: True)
    monkeypatch.setattr(script_runner.AttemptExecutionSandbox, "build_argv", lambda self, args: args)
    with bind_promotion_host(host):
        if entry == "replay":
            result = replay_evolution_candidate(
                owner.home_dir, "collect", code, descriptor,
                samples=[
                    SimpleNamespace(input_snapshot={"sample": number}, output_snapshot={"rows": 3})
                    for number in range(2)
                ],
            )
            assert result["verdict"] == "inconclusive"
            assert result["effect_outcome"] == "not_started"
            assert result["replayed"] == 1
            assert len(launches) == 1
        else:
            from agent_py_agent.agent.capability.skill_learning_validation import (
                default_machine_promotion_verifier,
            )

            ScriptStore(owner.home_dir).save_script(descriptor, code)
            candidate = {
                "kind": "workflow", "name": "sample", "description": "离线多步验证",
                "steps": [
                    {"step_id": step, "name": step, "mode": "deterministic_script", "script_id": "collect"}
                    for step in ("one", "two")
                ],
                "io_contract": {"outputs": ["rows"]},
            }
            verification = default_machine_promotion_verifier(candidate)
            assert verification["outcome"] == "permanent_reject"
            assert verification["reason"] == "WORKFLOW_CARRIER_RETIRED"
            result = promote_verified_asset(owner.home_dir, candidate)
            assert result is None
            assert len(launches) == 0


@pytest.mark.parametrize("mismatch", ["snapshot_host", "first_host", "current_host", "current_owner"])
def test_staging_refuses_a_changed_egress_authority(tmp_path, monkeypatch, mismatch):
    from dataclasses import replace

    from agent_py_agent.agent.user_space import owner_policy
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    owner = ensure_owner_home(tmp_path / "original")
    other = ensure_owner_home(tmp_path / "other")
    other_owner = ensure_owner_home(owner.root, OwnerIdentity.local_user("other"))
    paths = home_paths_with_owner(home_paths(owner.root), owner)
    host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    original_record = owner_policy.owner_egress_record

    def record(authority, policy, **kwargs):
        return {**original_record(authority, policy, **kwargs), "host_root": str(authority.home_paths.root)}

    # 原 auth 父还没有 #194 的字段，模拟其纯投影。代理联测走真实 owner_policy。
    monkeypatch.setattr(owner_policy, "owner_egress_record", record)
    with bind_promotion_host(host):
        initial = _staging_network_args(owner.home_dir)["network_egress"]
        if mismatch == "snapshot_host":
            initial["host_root"] = str(other.root)
        if mismatch == "first_host":
            host.home_paths = replace(paths, root=other.root)
            initial = None
        with _stage_dir(owner.home_dir, network_egress=initial) as stage:
            if mismatch in {"current_host", "current_owner"}:
                accepted = script_runner._resolve_staging_network_scope(stage, True, initial)
                assert accepted["host_root"] == str(owner.root)
                if mismatch == "current_host":
                    host.home_paths = replace(paths, root=other.root)
                else:
                    host.home_paths = home_paths_with_owner(home_paths(owner.root), other_owner)
            with pytest.raises(script_runner.SandboxUnavailableError) as caught:
                script_runner._resolve_staging_network_scope(stage, True, initial)
            assert caught.value.inner_code == "OWNER_PERMISSIONS_UNAVAILABLE"
            assert caught.value.effect_outcome == "not_started"


def test_staged_route_audits_and_rechecks_original_owner_after_hot_disable(tmp_path):
    import base64
    import http.client
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from agent_py_agent.agent.attempt.egress_broker import EgressBroker, plan_sandbox_egress

    audit = pytest.importorskip("agent_py_agent.agent.attempt.egress_audit", reason="需要集成 #194 的 broker 审计")
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(owner.root), owner)
    requests = []

    class Origin(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Origin) as origin:
        thread = Thread(target=origin.serve_forever, daemon=True)
        thread.start()
        try:
            port = origin.server_address[1]
            permissions = json.loads(owner.permissions_json.read_text(encoding="utf-8"))
            permissions["network"] = {"enabled": True, "egress": {
                "mode": "allowlist", "allow": [f"127.0.0.1:{port}"],
            }}
            owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")
            host = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
            with bind_promotion_host(host):
                initial = _staging_network_args(owner.home_dir)["network_egress"]
                with _stage_dir(owner.home_dir, network_egress=initial) as stage:
                    effective = script_runner._resolve_staging_network_scope(stage, True, initial)
                    broker = EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
                    plan = plan_sandbox_egress(effective, network_access=True, platform_name="Darwin", broker=broker)
                    try:
                        assert plan.route is not None
                        auth = base64.b64encode(f"egress:{plan.route.token}".encode()).decode()
                        client = http.client.HTTPConnection("127.0.0.1", plan.route.port, timeout=3)
                        url = f"http://127.0.0.1:{port}/stage"
                        try:
                            client.request("GET", url, headers={"Proxy-Authorization": f"Basic {auth}"})
                            response = client.getresponse()
                            assert response.status == 200 and response.read() == b"ok"
                            open_client = client.sock
                            assert open_client is not None
                            permissions["network"]["enabled"] = False
                            owner.permissions_json.write_text(json.dumps(permissions), encoding="utf-8")
                            client.request("GET", url, headers={"Proxy-Authorization": f"Basic {auth}"})
                            assert client.sock is open_client
                            response = client.getresponse()
                            status = response.status, response.getheader("X-My-Agent-Egress")
                            response.read()
                        finally:
                            client.close()
                    finally:
                        plan.release()
                        broker.close()
            rows = audit.EgressAuditStore(owner.root).page(owner_id=owner.owner_id)["entries"]
            assert (status, [row["decision"] for row in rows], requests) == (
                (403, "NETWORK_DISABLED"), ["deny", "allow"], ["/stage"],
            )
            assert rows[0]["code"] == "NETWORK_DISABLED"
        finally:
            origin.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()
