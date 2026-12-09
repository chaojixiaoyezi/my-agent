"""资产图 v2 动作：经真实 Gateway HTTP 入口（/plugin-host/v2/call）核对外壳、错误码、分页与游标、as_user、
飞书作用域 owner 与本机 main、保存路径（R2、草稿、CAS、幂等）、流程图与候选路由。"""
from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_host_api as api
from agent_py_agent.agent.assets.asset_descriptions import set_asset_description
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPServer
from agent_py_agent.agent.plugin_host import asset_graph_v2_handlers as handlers
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_asset_description_backfill import _monitor, _seed
from agent_py_agent.tests.test_plugin_host_v2_grants import http_request
from agent_py_agent.tests.test_plugin_public_private_isolation import active_install, local_users

CAPS = ("read", "assets.read", "write", "assets.write", "act_as_user")
FEISHU = OwnerIdentity.provider_user("feishu", "ou_bob")


@pytest.fixture(autouse=True)
def isolated_api():
    api.set_host_api_base("http://127.0.0.1:8420")
    yield
    api.set_host_api_base(None)


# LLM: 真实安装、真实组合根与回环 socket；飞书会话只经宿主会话校验器换成作用域 owner，不从请求体取身份。
# 函数用途: 启动带本机 main、飞书 owner 与本地用户 alice 的私有 Gateway HTTP 监听器。
@pytest.fixture
def host(tmp_path, monkeypatch):
    from agent_py_agent.agent.plugin_host import http_transport

    # 限流（每安装每 owner 每秒 10 读 2 写）另有专测；这里一条用例连发几十个调用，放宽名额只为不撞桶。
    monkeypatch.setattr(http_transport, "READ_RATE_COUNT", 1000)
    monkeypatch.setattr(http_transport, "WRITE_RATE_COUNT", 1000)
    users = local_users(tmp_path)
    main = ensure_owner_home(tmp_path).home_dir
    feishu = ensure_owner_home(tmp_path, FEISHU).home_dir
    alice = LocalUserStore(tmp_path).owner_home("alice").home_dir
    _, _, _, token = active_install(tmp_path, scope="public", caps=CAPS, selection={"target_user_ids": ["alice"]})
    server = GatewayHTTPServer(0, SimpleNamespace(state=tmp_path / "state.json"))
    server.plugin_host.composition.issuer._session_verifier = lambda root, session: (
        ensure_owner_home(root, FEISHU).identity if session == "bob-session" else None)
    server.start()
    try:
        yield SimpleNamespace(server=server, token=token, main=main, feishu=feishu, alice=alice, users=users)
    finally:
        server.stop()


def call(host, action, payload=None, *, key=None, session=None, as_user=None):
    row = {"schema": "plugin_host_call.v2", "action": action, "payload": payload or {}}
    if key is not None:
        row["idempotency_key"] = key
    if as_user is not None:
        row["as_user"] = {"user_id": as_user}
    headers = {"X-Plugin-User-Session": session} if session else None
    return http_request(host.server, host.token, row, headers)


def ok(host, action, payload=None, **options):
    status, result = call(host, action, payload, **options)
    assert status == 200 and result["ok"] is True, result
    return result


def error(host, action, payload=None, **options):
    status, result = call(host, action, payload, **options)
    assert result["ok"] is False, result
    return status, result["error"]["code"]


def _script(home, script_id, name=None):
    ScriptStore(home).save_script(AssetDescriptor(script_id, "script", name or script_id), "print('ok')\n")


def test_list_get_topology_usage_envelope_paging_and_errors(host, monkeypatch):
    _seed(host.main, workflows=1, scripts=6, skills=1)
    job_id = _monitor(host.main, ("local", "main", "local/main"), keep=True)
    set_asset_description(host.main, "script", "script_1", "按订单号汇总 bundle。" * 30, by_kind="user")
    result = ok(host, "assets.list", {"kind": "all", "include": ["description", "usage"], "limit": 3})
    assert set(result["meta"]) == {"trace_id", "action", "observed_at", "effective_owner", "provenance", "warnings"}
    assert result["meta"]["effective_owner"] == {"provider": "local", "owner_kind": "main", "owner_id": "main"}
    seen, page = [], result["data"]
    while True:
        assert len(page["items"]) <= 3
        seen.extend((row["kind"], row["id"]) for row in page["items"])
        if page["next_cursor"] is None:
            break
        page = ok(host, "assets.list", {"kind": "all", "include": ["description", "usage"], "limit": 3,
                                        "cursor": page["next_cursor"]})["data"]
    assert seen[0] == ("monitor", job_id) and len(seen) == len(set(seen)) == 9
    first = result["data"]["items"][0]
    assert first["alias"] and first["version"].isdigit() and first["description"] == "临时描述"
    assert first["usage"]["window_days"] == 7 and "rounds" in first["usage"]
    rows = ok(host, "assets.list", {"kind": "script", "query": "bundle"})["data"]["items"]
    assert [row["id"] for row in rows] == ["script_1"] and rows[0]["description_truncated"] is True
    assert len(rows[0]["description"]) == 200 and rows[0]["description_source"] == "user"
    assert rows[0]["used_by_count"] == 0 and "description_history" not in rows[0]
    assert ok(host, "assets.list", {"kind": "script"})["data"]["items"][0]["used_by_count"] == 1
    cursor = result["data"]["next_cursor"]
    assert error(host, "assets.list", {"kind": "script", "limit": 3, "cursor": cursor}) == (409, "CURSOR_EXPIRED")
    monkeypatch.setattr(handlers, "_CURSOR_TTL_SECONDS", -1)
    stale = ok(host, "assets.list", {"limit": 2})["data"]["next_cursor"]
    assert error(host, "assets.list", {"limit": 2, "cursor": stale}) == (409, "CURSOR_EXPIRED")
    monitor = ok(host, "assets.get", {"kind": "monitor", "id": first["alias"], "include": ["description_history"]})
    asset = monitor["data"]["asset"]
    assert asset["id"] == job_id and asset["logic_version"] >= 1 and asset["description_revision"] == 1
    assert asset["description_history"][0]["summary"] and asset["rules"][0]["schedule"]["kind"] == "every"
    assert "asset_description" not in asset["metadata"] and asset["creation_basis"] is None
    script = ok(host, "assets.get", {"kind": "script", "id": "script_0", "include": ["usage"]})["data"]["asset"]
    assert script["code"] == "print(0)\n" and script["used_by_count"] == 1 and script["usage"]["runs"] == 0
    skill = ok(host, "assets.get", {"kind": "skill", "id": "skill_0"})["data"]["asset"]
    assert skill["description_source"] == "none" and skill["lifecycle"] is None
    topology = ok(host, "assets.topology", {"root": "workflow:flow_0"})["data"]
    assert {node["key"] for node in topology["nodes"]} == {"workflow:flow_0", "script:script_0"}
    usage = ok(host, "assets.usage", {"kind": "monitor", "id": job_id, "window_days": 30})
    assert usage["meta"]["provenance"] == "projection" and usage["data"]["window_days"] == 30
    assert error(host, "assets.get", {"kind": "script", "id": "nope"}) == (404, "ASSET_NOT_FOUND")
    assert error(host, "assets.get", {"kind": "tool", "id": "x"}) == (400, "ASSET_KIND_INVALID")
    assert error(host, "assets.flow", {"root": {"kind": "script", "id": "script_0"}}) == (400, "FLOW_ROOT_UNSUPPORTED")
    assert error(host, "assets.topology", {"root": "script:nope"}) == (404, "ASSET_NOT_FOUND")
    assert error(host, "assets.usage", {"kind": "skill", "id": "nope"}) == (404, "ASSET_NOT_FOUND")
    assert error(host, "assets.list", {"kind": "all", "owner_id": "main"})[1] == "INVALID_SCHEMA"
    assert error(host, "assets.get", {"kind": "script", "id": "script_0", "user_id": "x"})[1] == "INVALID_SCHEMA"
    assert error(host, "assets.list", {}, key="readkey_1234567890")[1] == "INVALID_SCHEMA"


def test_save_paths_r2_draft_cas_and_idempotent_replay(host):
    _seed(host.main, workflows=0, scripts=1, skills=1)
    definition = {"descriptor": {"name": "巡检流程", "summary": "跑一轮"},
                  "steps": [{"step_id": "run", "name": "跑一轮", "mode": "deterministic_script", "script_id": "script_0"}]}
    payload = {"kind": "workflow", "id": "round_flow", "definition": definition}
    assert error(host, "assets.save", payload, key="save_flow_000000001") == (400, "ASSET_DESCRIPTION_STALE")
    saved = ok(host, "assets.save", {**payload, "description": "每轮先跑 script_0。"}, key="save_flow_000000002")["data"]
    assert saved["asset"] == {"kind": "workflow", "id": "round_flow"} and saved["revision"] == 1
    assert saved["description_revision"] == 1 and saved["draft"] is False
    replay = ok(host, "assets.save", {**payload, "description": "每轮先跑 script_0。"}, key="save_flow_000000002")["data"]
    assert replay == saved
    assert error(host, "assets.save", {**payload, "description": "别的"}, key="save_flow_000000002") == (
        409, "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD")
    changed = {**definition, "steps": [*definition["steps"], {"step_id": "log", "name": "记日志", "mode": "notification"}]}
    assert error(host, "assets.save", {**payload, "definition": changed, "expected_revision": 1},
                 key="save_flow_000000003") == (400, "ASSET_DESCRIPTION_STALE")
    assert error(host, "assets.save", {**payload, "definition": changed, "description": "加了记日志。",
                                       "expected_revision": 7}, key="save_flow_000000004") == (409, "ASSET_REVISION_CONFLICT")
    draft = ok(host, "assets.save", {**payload, "definition": changed, "draft": True}, key="save_flow_000000005")["data"]
    assert draft["draft"] is True and draft["revision"] is None
    workflow = ok(host, "assets.get", {"kind": "workflow", "id": "round_flow"})["data"]["asset"]
    assert workflow["draft"] is True and [step["step_id"] for step in workflow["steps"]] == ["run"]
    only = ok(host, "assets.save", {"kind": "workflow", "id": "round_flow", "description": "用户改的描述",
                                    "expected_revision": 1}, key="save_flow_000000006")["data"]
    assert only["revision"] == 1 and only["description_revision"] == 2
    got = ok(host, "assets.get", {"kind": "workflow", "id": "round_flow"})["data"]["asset"]
    assert got["description_source"] == "user" and got["description_updated_by"]["display"] == "插件页面"
    script = ok(host, "assets.save", {"kind": "script", "id": "new_script", "description": "打印 ok。",
                                      "definition": {"descriptor": {"name": "新脚本"}, "code": "print('ok')\n"}},
                key="save_script_00000001")["data"]
    assert script["revision"] == 1 and script["description_revision"] == 1
    # 页面保存是宿主登记（PA 只要求 agent 保存声明 effects，definition 也不收 effects）：新建记 undeclared，改逻辑沿用原声明。
    assert ScriptStore(host.main).get_script("new_script")["metadata"]["effects"] == "undeclared"
    ScriptStore(host.main).save_script(AssetDescriptor("declared_script", "script", "已声明", metadata={"effects": "read_only"}),
                                       "print('ok')\n")
    edited = ok(host, "assets.save", {"kind": "script", "id": "declared_script", "description": "改成打印 changed。",
                                      "definition": {"code": "print('changed')\n"}, "expected_revision": 1},
                key="save_script_00000003")["data"]
    assert edited["revision"] == 2 and ScriptStore(host.main).get_script("declared_script")["metadata"]["effects"] == "read_only"
    assert ok(host, "assets.save", {"kind": "skill", "id": "skill_0", "description": "先查再判。"},
              key="save_skill_000000001")["data"]["description_revision"] == 1
    assert error(host, "assets.save", {"kind": "monitor", "id": "job_x", "description": "x"},
                 key="save_monitor_0000001") == (403, "ASSET_READ_ONLY")
    assert error(host, "assets.save", {"kind": "skill", "id": "skill_0", "description": "x" * 4001},
                 key="save_skill_000000002") == (400, "ASSET_DESCRIPTION_INVALID")
    assert error(host, "assets.save", {"kind": "script", "id": "s2", "definition": {"code": "x"}, "description": "d"},
                 key="save_script_00000002") == (400, "ASSET_DEFINITION_INVALID")
    assert error(host, "assets.save", {"kind": "workflow", "id": "x", "description": "d", "definition": {
        "descriptor": {"name": "x", "credential_ref": "cred"}, "steps": []}}, key="save_flow_000000007")[1] == "INVALID_SCHEMA"
    assert error(host, "assets.save", {"kind": "script", "id": "script_0", "description": "d"}) == (400, "INVALID_SCHEMA")


def test_feishu_scoped_owner_as_user_and_main_are_isolated(host):
    _script(host.main, "main_script")
    _script(host.feishu, "bob_script")
    _script(host.alice, "alice_script")
    job_id = _monitor(host.feishu, ("feishu", "user", "providers/feishu/users/ou_bob"))
    bob = ok(host, "assets.list", {}, session="bob-session")
    assert bob["meta"]["effective_owner"]["provider"] == "feishu"
    assert {row["id"] for row in bob["data"]["items"]} == {"bob_script", job_id}
    alice = ok(host, "assets.list", {"kind": "script"}, as_user="alice")["data"]["items"]
    assert [row["id"] for row in alice] == ["alice_script"]
    assert [row["id"] for row in ok(host, "assets.list", {"kind": "script"})["data"]["items"]] == ["main_script"]
    assert error(host, "assets.get", {"kind": "script", "id": "bob_script"}) == (404, "ASSET_NOT_FOUND")
    assert error(host, "assets.get", {"kind": "script", "id": "main_script"}, session="bob-session") == (404, "ASSET_NOT_FOUND")
    flow = ok(host, "assets.flow", {"root": {"kind": "monitor", "id": job_id}}, session="bob-session")["data"]
    assert flow["root"] == f"monitor:{job_id}" and flow["nodes"][0]["type"] == "trigger"
    saved = ok(host, "assets.save", {"kind": "script", "id": "bob_script", "description": "飞书用户写的。"},
               key="feishu_save_0000001", session="bob-session")["data"]
    assert saved["description_revision"] == 1
    created = ok(host, "assets.save", {"kind": "script", "id": "bob_new", "description": "飞书用户在页面新建。",
                                       "definition": {"descriptor": {"name": "新脚本"}, "code": "print('ok')\n"}},
                 key="feishu_save_0000002", session="bob-session")["data"]
    assert created["revision"] == 1 and ScriptStore(host.feishu).get_script("bob_new")["metadata"]["effects"] == "undeclared"
    assert ScriptStore(host.main).get_script("bob_new") is None
    assert error(host, "assets.get", {"kind": "script", "id": "x"}, as_user="bob")[1] == "TARGET_DENIED"


def test_flow_over_http_uses_observed_refs_and_workflow_root(host, monkeypatch):
    from agent_py_agent.agent.assets import asset_usage

    _seed(host.main, workflows=1, scripts=2, skills=0)
    job_id = _monitor(host.main, ("local", "main", "local/main"))
    monkeypatch.setattr(asset_usage, "observed_refs", lambda home, job, window_days=3, now=None, limit=500: [
        {"kind": "script", "id": "script_1", "fingerprint": "sha256:1", "label": "", "rule_id": "", "count": 5, "rounds": 3}])
    flow = ok(host, "assets.flow", {"root": {"kind": "monitor", "id": job_id}, "observed_window_days": 3})["data"]
    edge = next(row for row in flow["edges"] if row.get("source") == "observed")
    assert edge["count"] == 5 and edge["to"].startswith("script:script_1@")
    assert {row["code"] for row in flow["warnings"]} == {"OBSERVED_NOT_DECLARED"}
    root = ok(host, "assets.flow", {"root": {"kind": "workflow", "id": "flow_0"}})["data"]
    assert root["root_group"].startswith("workflow:flow_0@") and root["edges"][0]["source"] == "declared"
    assert error(host, "assets.flow", {"root": {"kind": "workflow", "id": "nope"}}) == (404, "ASSET_NOT_FOUND")


def test_candidate_actions_route_to_s5_services(host, monkeypatch):
    calls = []
    module = ModuleType("agent_py_agent.agent.assets.asset_candidates")

    def list_candidates(owner_home, *, status="all", kind=None, source_monitor=None, limit=50, cursor=None):
        calls.append(("list", owner_home, status, kind, source_monitor, limit, cursor))
        start = int(cursor or 0)
        items = [{"candidate_id": f"cand_{index}", "kind": "script", "status": "pending"} for index in range(start, min(start + limit, 3))]
        return {"items": items, "next_cursor": str(start + limit) if start + limit < 3 else None}

    def approve_candidate(owner_home, candidate_id, *, name=None, description=None, rewire=False, actor):
        calls.append(("approve", candidate_id, name, description, rewire, actor))
        if candidate_id == "cand_9":
            error = ValueError("候选已经固化")
            error.code = "CANDIDATE_ALREADY_SETTLED"
            raise error
        return {"asset": {"kind": "script", "id": "sum_bundle", "version": "1"}, "rewire": {"status": "not_started"}}

    def reject_candidate(owner_home, candidate_id, *, reason="", actor):
        calls.append(("reject", candidate_id, reason, actor))
        raise ValueError("CANDIDATE_NOT_FOUND: 候选不存在")

    module.list_candidates, module.approve_candidate, module.reject_candidate = list_candidates, approve_candidate, reject_candidate
    monkeypatch.setitem(sys.modules, "agent_py_agent.agent.assets.asset_candidates", module)
    first = ok(host, "assets.candidates.list", {"limit": 2, "status": "pending"})["data"]
    assert [row["candidate_id"] for row in first["items"]] == ["cand_0", "cand_1"] and first["next_cursor"]
    second = ok(host, "assets.candidates.list", {"limit": 2, "status": "pending", "cursor": first["next_cursor"]})["data"]
    assert [row["candidate_id"] for row in second["items"]] == ["cand_2"] and second["next_cursor"] is None
    assert calls[1][-1] == "2" and calls[0][1] == host.main
    assert error(host, "assets.candidates.list", {"kind": "monitor"}) == (400, "ASSET_KIND_INVALID")
    approved = ok(host, "assets.candidates.approve", {"candidate_id": "cand_0", "rewire": True}, key="approve_000000001")
    assert approved["data"]["asset"]["id"] == "sum_bundle"
    assert calls[-1] == ("approve", "cand_0", None, None, True, {"kind": "user", "display": "插件页面"})
    assert error(host, "assets.candidates.approve", {"candidate_id": "cand_9"}, key="approve_000000002") == (
        409, "CANDIDATE_ALREADY_SETTLED")
    assert error(host, "assets.candidates.reject", {"candidate_id": "cand_x", "reason": "不需要"},
                 key="reject_0000000001") == (404, "CANDIDATE_NOT_FOUND")
    monkeypatch.setitem(sys.modules, "agent_py_agent.agent.assets.asset_candidates", None)
    assert error(host, "assets.candidates.list", {}) == (503, "HOST_NOT_READY")
    discovered = {row["action"]: row for row in ok(host, "host.capabilities.get")["data"]["actions"]}
    assert all(discovered[name]["available"] for name in handlers.ASSET_GRAPH_ACTIONS)
    assert json.dumps(discovered["assets.flow"]["payload_schema"]).count("root") >= 1
