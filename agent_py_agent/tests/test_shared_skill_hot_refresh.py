# LLM: #205 共享技能热刷新：真实 Home 布局（ensure_my_agent_home 镜像内置）、生产 SkillsService 与 owner 策略读口、
#   真实 Gateway HTTP 授权门（G1 + 具名管理员 + 管理员密码）。冻结 skill_service 单调时钟后 2 秒可信窗口永不过期，
#   原地修改只能靠刷新代次复核才在下一轮可见，断言不依赖机器快慢。
# 模块用途: 验证增删改下一轮可见、坏条目与符号链接隔离、有界扫描、原子写、并发刷新与读取、RBAC 拒绝、owner 过滤与缓存稳定。
from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import SkillsService, builtin_seed, skill_service
from agent_py_agent.agent.capability.skills import MAX_SKILL_BYTES
from agent_py_agent.agent.user_space import home_layout
from agent_py_agent.agent.user_space.home_layout import (
    ensure_my_agent_home,
    home_paths,
    refresh_shared_skill_index,
)
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_REFRESH = "/admin/skills/shared/refresh"
_PASSWORD = "Test-only admin password 205!"


# 函数用途: 在技能根下写一个带头部的 SKILL.md，返回文件路径。
def _write_skill(root: Path, name: str, description: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n按步骤执行。\n", encoding="utf-8")
    return path


# 函数用途: 原地改写 SKILL.md 正文（不新建目录项，目录 stat 不变）。
def _edit_in_place(path: Path, description: str) -> None:
    with path.open("r+", encoding="utf-8") as stream:
        stream.truncate(0)
        stream.write(f"---\nname: {path.parent.name}\ndescription: {description}\n---\n\n按步骤执行。\n")


# 函数用途: 读出索引的全部 JSONL 记录（半截文件会在这里解析失败）。
def _index_rows(paths) -> list[dict]:
    text = paths.shared_indexes_skills_jsonl.read_text(encoding="utf-8")
    assert text == "" or text.endswith("\n")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.fixture
def home(tmp_path):
    return ensure_my_agent_home(tmp_path / "home")


# 冻结单调时钟：可信窗口永不过期，原地修改只有代次复核才能在下一轮看到。
@pytest.fixture
def frozen_trust_window(monkeypatch):
    frozen = time.monotonic()
    monkeypatch.setattr(skill_service, "time", SimpleNamespace(monotonic=lambda: frozen, sleep=time.sleep))


# 函数用途: 以生产接线（真实 owner Home + resolve_effective_owner_policy）构造一个 owner 的 SkillsService。
def _owner_service(paths, provider_user: str, *, enabled_shared_skills=None) -> SkillsService:
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", provider_user))
    owner_paths = home_paths_with_owner(home_paths(paths.root), owner)
    if enabled_shared_skills is not None:
        policy = json.loads(owner_paths.owner_skill_policy_json.read_text(encoding="utf-8"))
        policy["enabled_shared_skills"] = list(enabled_shared_skills)
        owner_paths.owner_skill_policy_json.write_text(json.dumps(policy), encoding="utf-8")
    workspace = owner_paths.owner_home_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return SkillsService(home_paths=owner_paths, workspace_root=workspace,
                         policy_provider=lambda: resolve_effective_owner_policy(owner_paths))


# 函数用途: 返回快照里共享来源的启用技能 {名称: 描述}。
def _shared(service: SkillsService) -> dict[str, str]:
    return {entry.name: entry.description for entry in service.snapshot_for().enabled_entries() if entry.source == "shared"}


def test_live_owner_sees_add_modify_delete_on_next_turn_after_admin_refresh(home, frozen_trust_window):
    service = _owner_service(home, "ou_live")
    builtin = {entry.name for entry in service.snapshot_for().entries if entry.source == "builtin"}
    assert builtin and _shared(service) == {}

    skill = _write_skill(home.shared_skills_dir, "team-a", "v1")
    receipt = refresh_shared_skill_index(home)
    assert list(receipt) == ["ok", "total_skills", "shared_skills", "generation", "fingerprint", "skipped_invalid"]
    assert receipt["ok"] is True and receipt["shared_skills"] == 1 and receipt["skipped_invalid"] == []
    assert _shared(service) == {"team-a": "v1"}

    # 原地修改不改任何目录 stat；冻结时钟下只有刷新代次能让活跃服务立刻复核。
    _edit_in_place(skill, "v2")
    second = refresh_shared_skill_index(home)
    assert second["generation"] > receipt["generation"] and second["fingerprint"] != receipt["fingerprint"]
    assert _shared(service) == {"team-a": "v2"}
    assert {row["name"]: row["description"] for row in _index_rows(home) if row["source"] == "custom"} == {"team-a": "v2"}

    for path in sorted(skill.parent.iterdir()):
        path.unlink()
    skill.parent.rmdir()
    third = refresh_shared_skill_index(home)
    assert third["shared_skills"] == 0 and _shared(service) == {}
    assert third["total_skills"] == receipt["total_skills"] - 1
    # 指纹不需要手删：文件就是本次回执的指纹，后续启动同步按它幂等跳过。
    fingerprint_file = home.cache_dir / "skill_index.fingerprint"
    assert fingerprint_file.read_text(encoding="utf-8") == third["fingerprint"]
    mtime = home.shared_indexes_skills_jsonl.stat().st_mtime_ns
    ensure_my_agent_home(home.root)
    assert home.shared_indexes_skills_jsonl.stat().st_mtime_ns == mtime


def test_new_owner_home_sync_refreshes_index_and_live_owner_without_fingerprint_deletion(home, frozen_trust_window):
    live = _owner_service(home, "ou_existing")
    mirror_identity = home.shared_builtin_dir.stat().st_ino
    skill = _write_skill(home.shared_skills_dir, "team-b", "v1")
    # 新 owner 进入（Agent 构造同一入口 ensure_my_agent_home）即按指纹重建索引并递增代次，不必删指纹或重启。
    ensure_my_agent_home(home.root)
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"team-b"}
    assert _shared(live) == {"team-b": "v1"}
    _edit_in_place(skill, "v2")
    ensure_my_agent_home(home.root)
    assert _shared(live) == {"team-b": "v2"}
    assert _shared(_owner_service(home, "ou_new")) == {"team-b": "v2"}
    # 只有共享技能变化时内置镜像不整树重拷，活跃 owner 读 builtin 不会撞上删除窗口。
    assert home.shared_builtin_dir.stat().st_ino == mirror_identity


def test_refresh_isolates_corrupt_unreadable_and_symlinked_entries(home, tmp_path, caplog):
    shared = home.shared_skills_dir
    _write_skill(shared, "good", "healthy")
    (shared / "unterminated").mkdir()
    (shared / "unterminated" / "SKILL.md").write_text("---\nname: unterminated\ndescription: x\n", encoding="utf-8")
    (shared / "no-frontmatter").mkdir()
    (shared / "no-frontmatter" / "SKILL.md").write_text("plain text only\n", encoding="utf-8")
    (_write_skill(shared, "bad-meta", "d").parent / "skill_meta.json").write_text("[]", encoding="utf-8")
    (shared / "too-big").mkdir()
    (shared / "too-big" / "SKILL.md").write_text(
        "---\nname: too-big\ndescription: d\n---\n" + "x" * (MAX_SKILL_BYTES + 1), encoding="utf-8")
    outside = _write_skill(tmp_path / "outside", "evil", "outside-secret-description")
    (shared / "linked-dir").symlink_to(outside.parent, target_is_directory=True)
    (shared / "linked-file").mkdir()
    (shared / "linked-file" / "SKILL.md").symlink_to(outside)
    unreadable = _write_skill(shared, "unreadable", "d")
    unreadable.chmod(0)
    caplog.set_level(logging.WARNING, logger=builtin_seed.__name__)
    try:
        receipt = refresh_shared_skill_index(home)
    finally:
        unreadable.chmod(0o600)

    codes = {Path(entry["path"]).relative_to(shared).parts[0]: entry["code"] for entry in receipt["skipped_invalid"]}
    expected = {"unterminated": "SKILL_PARSE_FAILED", "no-frontmatter": "SKILL_PARSE_FAILED",
                "bad-meta": "SKILL_PARSE_FAILED", "too-big": "SKILL_PARSE_FAILED",
                "linked-dir": "SKILL_PATH_ESCAPE", "linked-file": "SKILL_PATH_ESCAPE"}
    if os.geteuid() != 0:
        expected["unreadable"] = "SKILL_READ_FAILED"
    assert codes == expected
    assert all(set(entry) == {"path", "source", "code", "message"} and entry["source"] == "custom"
               for entry in receipt["skipped_invalid"])
    rows = _index_rows(home)
    assert [row["name"] for row in rows if row["source"] == "custom"] == ["good"] + (
        ["unreadable"] if os.geteuid() == 0 else [])
    assert receipt["shared_skills"] == len(rows) - sum(row["source"] == "builtin" for row in rows)
    assert sum(row["source"] == "builtin" for row in rows) >= 20  # 坏共享条目不挡内置
    assert "outside-secret-description" not in home.shared_indexes_skills_jsonl.read_text(encoding="utf-8")
    warned = [json.loads(record.getMessage().split(": ", 1)[1]) for record in caplog.records
              if record.name == builtin_seed.__name__ and record.levelno == logging.WARNING]
    assert sorted(entry["code"] for entry in warned) == sorted(entry["code"] for entry in receipt["skipped_invalid"])


def test_refresh_scan_is_bounded_by_depth_and_count(home, monkeypatch):
    shared = home.shared_skills_dir
    _write_skill(shared / "d1" / "d2" / "d3" / "d4" / "d5", "d6", "depth six")
    _write_skill(shared / "d1" / "d2" / "d3" / "d4" / "d5" / "d6", "d7", "depth seven")
    receipt = refresh_shared_skill_index(home)
    assert [row["name"] for row in _index_rows(home) if row["source"] == "custom"] == ["d6"]
    assert receipt["shared_skills"] == 1

    for name in ("a1", "a2", "a3"):
        _write_skill(shared, name, "d")
    monkeypatch.setattr(skill_service, "_MAX_SKILLS_PER_ROOT_COUNT", 2)
    limited = refresh_shared_skill_index(home)
    assert [row["name"] for row in _index_rows(home) if row["source"] == "custom"] == ["a1", "a2"]
    assert [entry["code"] for entry in limited["skipped_invalid"] if entry["source"] == "custom"] == ["SKILL_ROOT_LIMIT"]


def test_index_and_fingerprint_are_replaced_atomically(home, monkeypatch):
    _write_skill(home.shared_skills_dir, "team-c", "v1")
    real = builtin_seed.write_text_atomic_beneath
    written = []
    monkeypatch.setattr(builtin_seed, "write_text_atomic_beneath",
                        lambda root, parts, text: written.append(Path(root, *parts)) or real(root, parts, text))
    first = refresh_shared_skill_index(home)
    fingerprint_file = home.cache_dir / "skill_index.fingerprint"
    assert written == [home.shared_indexes_skills_jsonl, fingerprint_file]
    before_index = home.shared_indexes_skills_jsonl.read_bytes()

    _write_skill(home.shared_skills_dir, "team-d", "v1")
    real_rename = os.rename

    def failing_rename(source, target, *args, **kwargs):
        if str(target).endswith("skills.jsonl"):
            raise OSError(28, "fixture disk full")
        return real_rename(source, target, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "rename", failing_rename)
        with pytest.raises(OSError):
            refresh_shared_skill_index(home)
    # 替换失败：旧索引完整保留、指纹未前移、不留临时文件；下一次启动同步按指纹差异自动重建。
    assert home.shared_indexes_skills_jsonl.read_bytes() == before_index
    assert fingerprint_file.read_text(encoding="utf-8") == first["fingerprint"]
    assert sorted(path.name for path in home.shared_indexes_dir.iterdir()) == sorted(
        path.name for path in home.shared_indexes_dir.iterdir() if ".tmp" not in path.name)
    ensure_my_agent_home(home.root)
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"team-c", "team-d"}


def test_concurrent_refresh_and_reads_never_observe_partial_state(home):
    service = _owner_service(home, "ou_reader")
    builtin = {entry.name for entry in service.snapshot_for().entries if entry.source == "builtin"}
    baseline = refresh_shared_skill_index(home)
    builtin_rows = baseline["total_skills"] - baseline["shared_skills"]
    errors: list[BaseException] = []
    stop = threading.Event()

    # 函数用途: 并发写入共享技能并刷新。
    def refresher(index: int) -> None:
        try:
            for step in range(4):
                _write_skill(home.shared_skills_dir, f"c{index}-{step}", "d")
                refresh_shared_skill_index(home)
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    # 函数用途: 并发读取快照与索引，断言从不见到半截索引或缺失的内置技能。
    def reader() -> None:
        try:
            while not stop.is_set():
                names = {entry.name for entry in service.snapshot_for().entries if entry.source == "builtin"}
                assert names == builtin
                assert sum(row["source"] == "builtin" for row in _index_rows(home)) == builtin_rows
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=refresher, args=(index,)) for index in range(3)]
    for thread in readers + writers:
        thread.start()
    for thread in writers:
        thread.join(timeout=60)
    stop.set()
    for thread in readers:
        thread.join(timeout=60)
    assert errors == []
    final = refresh_shared_skill_index(home)
    assert final["shared_skills"] == 12
    assert set(_shared(service)) == {f"c{index}-{step}" for index in range(3) for step in range(4)}


def test_concurrent_home_syncs_rebuild_once_per_change(home, monkeypatch):
    _write_skill(home.shared_skills_dir, "team-sync", "v1")
    real = builtin_seed._rebuild_locked
    rebuilds = []
    monkeypatch.setattr(builtin_seed, "_rebuild_locked", lambda *args: rebuilds.append(args[-1]) or real(*args))
    barrier = threading.Barrier(4)
    totals: list[int] = []

    # 函数用途: 多个新 owner 同时进入时并发执行启动同步。
    def sync() -> None:
        barrier.wait(timeout=30)
        totals.append(builtin_seed.sync_skill_index(*home_layout._skill_index_paths(home)))

    threads = [threading.Thread(target=sync) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    # 同一指纹只重建一次；其余调用在锁内复核到新指纹后直接返回同一总数。
    assert len(rebuilds) == 1 and len(set(totals)) == 1 and len(totals) == 4
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"team-sync"}


def test_owner_enabled_shared_skills_filter_survives_refresh(home):
    restricted = _owner_service(home, "ou_restricted", enabled_shared_skills=("alpha",))
    everyone = _owner_service(home, "ou_everyone")
    _write_skill(home.shared_skills_dir, "alpha", "a")
    _write_skill(home.shared_skills_dir, "beta", "b")
    refresh_shared_skill_index(home)
    assert set(_shared(restricted)) == {"alpha"}
    assert restricted.snapshot_for().resolve("beta") is None
    assert set(_shared(everyone)) == {"alpha", "beta"}


def test_unchanged_refresh_keeps_snapshot_identity_order_and_index_bytes(home):
    service = _owner_service(home, "ou_cache")
    _write_skill(home.shared_skills_dir, "zeta", "z")
    _write_skill(home.shared_skills_dir, "alpha", "a")
    first_receipt = refresh_shared_skill_index(home)
    first = service.snapshot_for()
    index_bytes = home.shared_indexes_skills_jsonl.read_bytes()
    second_receipt = refresh_shared_skill_index(home)
    # 磁盘未变：签名不变，仍是同一冻结快照（提示词逐字节不变），索引字节与指纹一致，顺序确定。
    assert service.snapshot_for() is first
    assert second_receipt["fingerprint"] == first_receipt["fingerprint"]
    assert home.shared_indexes_skills_jsonl.read_bytes() == index_bytes
    assert [(entry.source, entry.name) for entry in first.entries] == sorted((entry.source, entry.name) for entry in first.entries)


# ---------------------------------------------------------------- admin HTTP + CLI


@pytest.fixture
def gateway(tmp_path):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.admin_password import set_admin_password
    from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware

    root = tmp_path / "isolated"
    paths = ensure_my_agent_home(root)
    main = ensure_owner_home(root)
    config = AgentConfig(my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-deploy-only",
                         gateway_edge_identity_required=True, enable_plugins=False, enable_subagents=False,
                         audit_log_path=str(tmp_path / "audit"))
    agent = SimpleNamespace(config=config, home_paths=home_paths_with_owner(home_paths(root), main))
    set_admin_password(root, _PASSWORD)
    with ExitStack() as stack:
        server = GatewayHTTPServer(0, gateway_paths_from_root(root / "gateway"), params=GatewayHTTPServerParams(
            agent=agent, auth_middleware=_build_gateway_auth_middleware(config)))
        server.start()
        stack.callback(server.stop)
        port = server.server.server_address[1]
        credential = load_local_client_credential(root)
        headers = {"X-Gateway-Token": credential, "X-User-Id": "admin", "X-Channel": "cli",
                   "X-My-Agent-Admin-Password": _PASSWORD}

        # 函数用途: 向测试 Gateway 发一条请求并断言响应不回显凭据或口令。
        def request(path=_REFRESH, *, wire_headers=None, method="POST"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request(method, path, headers=dict(headers if wire_headers is None else wire_headers))
                response = connection.getresponse()
                raw = response.read()
                assert credential.encode() not in raw and _PASSWORD.encode() not in raw
                return response.status, json.loads(raw)
            finally:
                connection.close()

        yield SimpleNamespace(root=root, paths=paths, request=request, headers=headers,
                              credential=credential, audit_dir=tmp_path / "audit")


def test_admin_refresh_endpoint_returns_receipt_bumps_generation_and_audits(gateway, frozen_trust_window):
    service = _owner_service(gateway.paths, "ou_http")
    skill = _write_skill(gateway.paths.shared_skills_dir, "team-http", "v1")
    status, body = gateway.request()
    assert status == 200, body
    assert body["ok"] is True and body["shared_skills"] == 1 and body["skipped_invalid"] == []
    assert body["audit_recorded"] is True and isinstance(body["generation"], int)
    assert _shared(service) == {"team-http": "v1"}
    _edit_in_place(skill, "v2")
    status, again = gateway.request()
    assert status == 200 and again["generation"] > body["generation"]
    assert _shared(service) == {"team-http": "v2"}
    audit_text = "".join(path.read_text(encoding="utf-8") for path in sorted(gateway.audit_dir.rglob("*.jsonl")))
    rows = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    refreshes = [row for row in rows if row["action"] == "ADMIN_ACCESS" and row["target_type"] == "shared_skills"]
    assert [(row["status"], row["details"]["generation"]) for row in refreshes] == [
        ("success", body["generation"]), ("success", again["generation"])]
    assert _PASSWORD not in audit_text and gateway.credential not in audit_text
    # 带查询串不是同一路由；GET 不开放。
    assert gateway.request(f"{_REFRESH}?force=1")[0] == 404
    assert gateway.request(method="GET")[0] == 404


def test_admin_refresh_storage_failure_is_structured_retryable_and_audited(gateway, monkeypatch):
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS

    # 函数用途: 模拟共享目录读写失败的刷新。
    def broken(paths):
        raise OSError(5, "fixture io error")

    monkeypatch.setattr(home_layout, "refresh_shared_skill_index", broken)
    generation = skill_service._public_skill_generation
    status, body = gateway.request()
    assert status == 503 and body["ok"] is False and body["error_code"] == "SHARED_SKILL_REFRESH_FAILED"
    assert body["effect_outcome"] == "unknown" and body["retry"] is True and body["next_action"]
    assert ERROR_CONTRACTS["SHARED_SKILL_REFRESH_FAILED"].retryable is True
    assert skill_service._public_skill_generation == generation
    rows = [json.loads(line) for path in sorted(gateway.audit_dir.rglob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(row["status"], row["details"]["error_code"]) for row in rows if row["target_type"] == "shared_skills"] == [
        ("error", "SHARED_SKILL_REFRESH_FAILED")]


def test_audit_helper_reports_unrecorded_instead_of_raising(monkeypatch, tmp_path):
    from agent_py_agent.agent.agent_core import audit_dispatch

    # 类用途: 审计写入失败的替身记录器。
    class _BrokenLogger:
        enabled = True

        # 函数用途: 模拟审计文件写入失败。
        def log(self, params):
            raise OSError(28, "fixture audit disk full")

    config = SimpleNamespace(audit_log_path=str(tmp_path / "audit"))
    monkeypatch.setattr(audit_dispatch, "_logger_for", lambda _config: _BrokenLogger())
    arguments = {"user_id": "admin", "channel": "cli", "target_type": "shared_skills", "target_id": "refresh",
                 "ok": True, "details": {}}
    assert audit_dispatch.audit_admin_action(config, **arguments) is False
    assert audit_dispatch.audit_admin_action(SimpleNamespace(audit_log_path=""), **arguments) is False


@pytest.mark.parametrize("variant", ["no_g1", "missing_password", "wrong_password", "ordinary", "auditor", "group",
                                     "subagent", "deployment_token", "plugin_token"])
def test_refresh_endpoint_rejects_non_admin_callers_before_any_scan(gateway, monkeypatch, variant):
    from agent_py_agent.agent import plugin_host_api
    from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
    from agent_py_agent.agent.user_space.local_user_store import LocalUserStore

    headers = dict(gateway.headers)
    if variant == "no_g1":
        del headers["X-Gateway-Token"]
    elif variant == "missing_password":
        del headers["X-My-Agent-Admin-Password"]
    elif variant == "wrong_password":
        headers["X-My-Agent-Admin-Password"] = "wrong-fixture-password"
    elif variant == "ordinary":
        headers["X-User-Id"] = "ordinary-web-user"
    elif variant == "auditor":
        LocalUserLifecycle(LocalUserStore(gateway.root)).create(
            "auditor", idempotency_key="create_auditor_000000001", actor_owner="local/main", in_audit_group=True)
        headers["X-User-Id"] = "auditor"
    elif variant == "group":
        headers.update({"X-Channel": "feishu", "X-Channel-Chat-Type": "group", "X-Channel-Chat-Id": "oc_group"})
    elif variant == "subagent":
        headers["X-Channel"] = "subagent"
    elif variant == "deployment_token":
        headers["X-Gateway-Token"] = "fixture-deploy-only"
    else:
        del headers["X-Gateway-Token"]
        headers["X-Plugin-Host-Token"] = plugin_host_api.issue_host_api_env(
            SimpleNamespace(), "fixture.plugin").get(plugin_host_api.HOST_API_TOKEN_ENV, "fixture-plugin-token")
    calls = []
    monkeypatch.setattr(home_layout, "refresh_shared_skill_index", lambda paths: calls.append(paths))
    generation = skill_service._public_skill_generation
    _write_skill(gateway.paths.shared_skills_dir, "denied-skill", "d")
    index_before = gateway.paths.shared_indexes_skills_jsonl.read_bytes()
    status, body = gateway.request(wire_headers=headers)
    assert status == 403 and body["error_code"] in {
        "ADMIN_AUTHORITY_REQUIRED", "LOCAL_CREDENTIAL_REQUIRED", "GATEWAY_EDGE_IDENTITY_FORBIDDEN"}
    assert body.get("effect_outcome", "not_started") == "not_started"
    assert calls == [] and skill_service._public_skill_generation == generation
    assert gateway.paths.shared_indexes_skills_jsonl.read_bytes() == index_before


def test_admin_cli_refresh_prints_receipt_and_refuses_non_local_main(home, monkeypatch, capsys):
    from agent_py_agent.agent import settings
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli import admin_identity_commands as commands
    from agent_py_agent.cli.parser import build_parser

    _write_skill(home.shared_skills_dir, "cli-skill", "from cli")
    args = build_parser().parse_args(["admin", "skills", "refresh", "--json"])
    assert args.func is commands.cmd_admin_skills_refresh
    with monkeypatch.context() as local:
        local.setattr(commands, "_local_main_config", lambda _args, _subject: (AgentConfig(), home.root))
        assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["shared_skills"] == 1 and payload["audit_recorded"] is False
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"cli-skill"}

    calls = []
    monkeypatch.setattr(home_layout, "refresh_shared_skill_index", lambda paths: calls.append(paths))
    monkeypatch.setattr(settings, "load_config", lambda _path: AgentConfig(
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="ou_not_main"))
    assert args.func(build_parser().parse_args(["admin", "skills", "refresh"])) == 2
    assert calls == [] and "共享技能刷新只能在本机主用户" in capsys.readouterr().err
