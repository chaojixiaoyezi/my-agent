# LLM: #205 共享技能热刷新：真实 Home 布局（ensure_my_agent_home 镜像内置）、生产 SkillsService 与 owner 策略读口、
#   真实 Gateway HTTP 授权门（G1 + 具名管理员 + 管理员密码）。冻结 skill_service 单调时钟后 2 秒可信窗口永不过期，
#   原地修改只能靠刷新代次复核才在下一轮可见，断言不依赖机器快慢。
# 模块用途: 验证增删改下一轮可见、坏条目与符号链接隔离、有界扫描、原子写、并发刷新与读取、RBAC 拒绝、owner 过滤与缓存稳定。
from __future__ import annotations

import errno
import http.client
import json
import logging
import os
import subprocess
import sys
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


# ---------------------------------------------------------------- B1: Q06/ADV-9, Q07, ADV-6, Q04, Q05


# 函数用途: 只对一个路径注入持续的 EACCES（其余调用照常），不改动真实目录权限。
def _deny(monkeypatch, name: str, target: Path) -> None:
    real = getattr(os, name)
    denied = os.fspath(target)

    # 函数用途: 命中目标路径时抛权限错误，否则转给真实系统调用。
    def wrapper(path, *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == denied:
            raise PermissionError(errno.EACCES, "fixture permission denied", denied)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, name, wrapper)


# 函数用途: 记录一次已发布代次（索引字节、指纹字节、内置镜像身份、进程公开代次）。
def _published_state(paths) -> tuple:
    fingerprint_file = paths.cache_dir / "skill_index.fingerprint"
    return (paths.shared_indexes_skills_jsonl.read_bytes(), fingerprint_file.read_bytes(),
            paths.shared_builtin_dir.stat().st_ino, skill_service._public_skill_generation)


@pytest.mark.parametrize("fault", ["lstat", "scandir"])
def test_b1_q06_unreadable_shared_root_keeps_previous_generation(home, monkeypatch, caplog, fault):
    _write_skill(home.shared_skills_dir, "team-q06", "v1")
    receipt = refresh_shared_skill_index(home)
    assert receipt["shared_skills"] == 1
    before = _published_state(home)
    caplog.set_level(logging.WARNING, logger=builtin_seed.__name__)
    with monkeypatch.context() as patch:
        _deny(patch, fault, home.shared_skills_dir)
        # 整根不可枚举：显式刷新如实失败（errno 保留）。
        with pytest.raises(builtin_seed.SkillRootUnreadableError) as raised:
            refresh_shared_skill_index(home)
        assert raised.value.errno == errno.EACCES
        # Agent 构造期同步：不报错、不覆盖上一代，返回上一代条数并记告警。
        assert builtin_seed.sync_skill_index(*home_layout._skill_index_paths(home)) == receipt["total_skills"]
        if fault == "scandir":
            ensure_my_agent_home(home.root)
    assert _published_state(home) == before
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"team-q06"}
    assert any("last published generation" in record.getMessage() for record in caplog.records)


def test_b1_q06_absent_empty_root_and_single_bad_skill_still_publish(home, monkeypatch):
    _write_skill(home.shared_skills_dir, "good", "g")
    bad = _write_skill(home.shared_skills_dir, "bad", "b").parent
    with monkeypatch.context() as patch:
        _deny(patch, "scandir", bad)
        receipt = refresh_shared_skill_index(home)
    assert receipt["ok"] is True and receipt["shared_skills"] == 1
    assert [(Path(entry["path"]).name, entry["code"]) for entry in receipt["skipped_invalid"]] == [
        ("bad", "SKILL_READ_FAILED")]
    for child in sorted(home.shared_skills_dir.rglob("*"), reverse=True):
        child.rmdir() if child.is_dir() else child.unlink()
    assert refresh_shared_skill_index(home)["shared_skills"] == 0  # 有效空目录照常发布
    home.shared_skills_dir.rmdir()
    assert refresh_shared_skill_index(home)["ok"] is True  # 可选根缺失（ENOENT）= 有效空清单


def test_b1_q06_http_and_cli_report_unreadable_root_as_failure(gateway, monkeypatch, capsys):
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli import admin_identity_commands as commands

    _write_skill(gateway.paths.shared_skills_dir, "team-q06-http", "v1")
    status, body = gateway.request()
    assert status == 200 and body["shared_skills"] == 1
    before = _published_state(gateway.paths)
    with monkeypatch.context() as patch:
        _deny(patch, "scandir", gateway.paths.shared_skills_dir)
        status, failed = gateway.request()
        patch.setattr(commands, "_local_main_config", lambda _args, _subject: (AgentConfig(), gateway.root))
        assert commands.cmd_admin_skills_refresh(SimpleNamespace(json=True)) == 1
    assert status == 503 and failed["ok"] is False and failed["error_code"] == "SHARED_SKILL_REFRESH_FAILED"
    assert json.loads(capsys.readouterr().err)["error_code"] == "SHARED_SKILL_REFRESH_FAILED"
    assert _published_state(gateway.paths) == before
    rows = [json.loads(line) for path in sorted(gateway.audit_dir.rglob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["status"] for row in rows if row["target_type"] == "shared_skills"] == ["success", "error"]


def test_b1_q07_stale_index_paired_with_newer_fingerprint_is_rebuilt(home):
    _write_skill(home.shared_skills_dir, "q07-a", "a")
    refresh_shared_skill_index(home)
    stale_index = home.shared_indexes_skills_jsonl.read_bytes()
    _write_skill(home.shared_skills_dir, "q07-b", "b")
    refresh_shared_skill_index(home)
    # 两个进程交错发布的结果：旧发布者的索引落在新发布者的指纹之后。
    home.shared_indexes_skills_jsonl.write_bytes(stale_index)
    builtin_seed.sync_skill_index(*home_layout._skill_index_paths(home))
    assert {row["name"] for row in _index_rows(home) if row["source"] == "custom"} == {"q07-a", "q07-b"}


def test_b1_q07_publisher_waits_for_writer_lock_held_by_another_process(home, monkeypatch):
    lock_path = home.cache_dir / "skill_index.fingerprint.lock"
    script = ("import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
              "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('locked', flush=True)\nsys.stdin.readline()\n")
    started = threading.Event()
    real = builtin_seed._rebuild_locked
    monkeypatch.setattr(builtin_seed, "_rebuild_locked", lambda *args: started.set() or real(*args))
    # 放宽既有等待上界，保证持锁进程释放前本次刷新一直在等（不因有界等待超时提前失败）。
    monkeypatch.setattr(builtin_seed, "CACHE_TRUST_AGE_SECONDS", 60.0)
    result: dict = {}
    holder = subprocess.Popen([sys.executable, "-I", "-c", script, str(lock_path)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    worker = threading.Thread(target=lambda: result.setdefault("receipt", refresh_shared_skill_index(home)))
    try:
        assert holder.stdout.readline().strip() == "locked"
        worker.start()
        # 另一进程持同一 Home 的写者锁：本进程不得开始重建。
        assert not started.wait(1.0)
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=30)
        holder.stdout.close()
        holder.stdin.close()
    worker.join(timeout=60)
    assert started.is_set() and result["receipt"]["ok"] is True


def test_b1_adv6_interrupted_public_validation_is_retried(home, monkeypatch, frozen_trust_window):
    service = _owner_service(home, "ou_adv6")
    _write_skill(home.shared_skills_dir, "adv6", "v1")
    service.snapshot_for()
    skill_service.bump_public_skill_generation()
    real = skill_service._root_signature_part
    calls: list[tuple[str, bool]] = []
    interrupts: list[str] = []

    # 函数用途: 第一次公开根复核时中断，其余照常。
    def interrupted(root, generations, tree_cache, *, validate=False):
        calls.append((root.source, validate))
        if validate and root.source == "shared" and not interrupts:
            interrupts.append(root.source)
            raise InterruptedError("fixture interrupted validation")
        return real(root, generations, tree_cache, validate=validate)

    monkeypatch.setattr(skill_service, "_root_signature_part", interrupted)
    with pytest.raises(InterruptedError):
        service.snapshot_for()
    calls.clear()
    service.snapshot_for()
    # 中断的那一轮没有完成复核：下一次发现仍须复核公开根。
    assert ("shared", True) in calls and ("builtin", True) in calls
    calls.clear()
    service.snapshot_for()
    assert ("shared", True) not in calls


def test_b1_q04_admin_and_runtime_reject_the_same_linked_entries(home, tmp_path):
    shared = home.shared_skills_dir
    _write_skill(shared, "plain", "p")
    aliased = _write_skill(shared / ".store", "aliased", "reachable only through an in-root link")
    (shared / "alias").mkdir()
    (shared / "alias" / "SKILL.md").symlink_to(aliased)
    twin = _write_skill(tmp_path / "elsewhere", "hardlinked", "second name of an outside file")
    (shared / "hardlinked").mkdir()
    os.link(twin, shared / "hardlinked" / "SKILL.md")
    receipt = refresh_shared_skill_index(home)
    service = _owner_service(home, "ou_q04")
    admin = {row["name"] for row in _index_rows(home) if row["source"] == "custom"}
    assert admin == set(_shared(service)) == {"plain"}
    expected = {("alias", "SKILL_PATH_ESCAPE"), ("hardlinked", "SKILL_PATH_ESCAPE")}
    assert {(Path(entry["path"]).relative_to(shared).parts[0], entry["code"])
            for entry in receipt["skipped_invalid"]} == expected
    assert {(Path(error.path).relative_to(shared).parts[0], error.code)
            for error in service.snapshot_for().errors if error.source == "shared"} == expected


def test_b1_q04_linked_shared_root_is_rejected_by_admin_and_runtime(home, tmp_path):
    import shutil

    service = _owner_service(home, "ou_q04_root")
    assert _shared(service) == {}
    outside = tmp_path / "outside-root"
    _write_skill(outside, "outside-root-skill", "o")
    shutil.rmtree(home.shared_skills_dir)
    home.shared_skills_dir.symlink_to(outside, target_is_directory=True)
    receipt = refresh_shared_skill_index(home)
    assert receipt["shared_skills"] == 0
    assert [entry["code"] for entry in receipt["skipped_invalid"]] == ["SKILL_PATH_ESCAPE"]
    assert _shared(service) == {}
    assert [error.code for error in service.snapshot_for().errors if error.source == "shared"] == ["SKILL_PATH_ESCAPE"]


def test_b1_q04_public_body_is_read_through_the_verified_handle(home):
    shared = home.shared_skills_dir
    target = _write_skill(shared, "real", "r")
    (shared / "alias").mkdir()
    (shared / "alias" / "SKILL.md").symlink_to(target)
    item, error = skill_service._read_manifest_item(skill_service.SkillRoot(shared, "shared"), shared / "alias" / "SKILL.md")
    assert item is None and error.code == "SKILL_PATH_ESCAPE"
    item, error = skill_service._read_manifest_item(skill_service.SkillRoot(shared, "shared"), target)
    assert error is None and item.text == target.read_text(encoding="utf-8")


def test_b1_q05_runtime_cold_walk_skips_hidden_and_too_deep_subtrees(home, monkeypatch):
    shared = home.shared_skills_dir
    _write_skill(shared, "visible", "v")
    deep = shared.joinpath(*(f"d{level}" for level in range(1, 10)))
    deep.mkdir(parents=True)
    hidden = shared / ".git" / "objects" / "aa"
    hidden.mkdir(parents=True)
    (hidden / "blob").write_text("x", encoding="utf-8")
    service = _owner_service(home, "ou_q05_walk")
    skill_service.bump_public_skill_generation()
    listed: list[Path] = []
    real = os.scandir

    # 函数用途: 记录每次列目录的路径后转给真实 scandir。
    def recording(path=".", *args):
        if not isinstance(path, int):
            listed.append(Path(os.fspath(path)))
        return real(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", recording)
        assert set(_shared(service)) == {"visible"}
    inside = [path.relative_to(shared) for path in listed if path.is_relative_to(shared)]
    assert Path("visible") in inside
    assert [path for path in inside if any(part.startswith(".") for part in path.parts)] == []
    assert max(len(path.parts) for path in inside) <= skill_service._MAX_SCAN_DEPTH


def test_b1_q07_held_publisher_lock_bounds_construction_and_refresh(home, monkeypatch, caplog):
    bound = 0.3
    monkeypatch.setattr(builtin_seed, "CACHE_TRUST_AGE_SECONDS", bound)
    _write_skill(home.shared_skills_dir, "q07-wait", "v1")  # 来源已变：普通同步需要重建
    before = _published_state(home)
    published = len(_index_rows(home))
    caplog.set_level(logging.WARNING, logger=builtin_seed.__name__)
    script = ("import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
              "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('locked', flush=True)\nsys.stdin.readline()\n")
    holder = subprocess.Popen([sys.executable, "-I", "-c", script, str(home.cache_dir / "skill_index.fingerprint.lock")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        # Agent 构造期同步：最多等既有上界，随后沿用上一代索引，不报错也不改写。
        assert builtin_seed.sync_skill_index(*home_layout._skill_index_paths(home)) == published
        assert bound <= time.monotonic() - started
        # 管理员刷新同样有界，超时如实失败（BlockingIOError 走既有 503/返回 1 分支）。
        with pytest.raises(BlockingIOError):
            refresh_shared_skill_index(home)
        assert _published_state(home) == before
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=30)
        holder.stdout.close()
        holder.stdin.close()
    assert any("last published generation" in record.getMessage() for record in caplog.records)
    # 写者锁释放后，下一次普通同步完成发布。
    assert builtin_seed.sync_skill_index(*home_layout._skill_index_paths(home)) == published + 1


def test_b1_a4_transient_root_scan_error_is_retried_not_cached(home, monkeypatch, frozen_trust_window):
    shared = home.shared_skills_dir
    names = {"alpha", "beta", "gamma", "delta"}
    for name in sorted(names):
        _write_skill(shared, name, "d")
    service = _owner_service(home, "ou_a4")
    failures: list[str] = []
    real = os.scandir

    # 函数用途: 只让发现期下一次列共享根失败一次（EIO），其后恢复。
    def flaky(path=".", *args):
        if not isinstance(path, int) and os.fspath(path) == str(shared) and not failures:
            failures.append(os.fspath(path))
            raise OSError(errno.EIO, "fixture transient io error", os.fspath(path))
        return real(path, *args)

    proxy = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith("__")})
    proxy.scandir = flaky

    # 函数用途: 返回快照里共享来源的技能名与共享来源错误码。
    def view(snapshot):
        return ({entry.name for entry in snapshot.enabled_entries() if entry.source == "shared"},
                [error.code for error in snapshot.errors if error.source == "shared"])

    with monkeypatch.context() as patch:
        patch.setattr(builtin_seed, "os", proxy)
        first = service.snapshot_for()
    assert failures and view(first) == (set(), ["SKILL_READ_FAILED"])
    # 冻结时钟（可信窗永不过期）：不完整的整根结果不得按健康签名缓存，下一次调用自动恢复。
    assert [view(service.snapshot_for()) for _ in range(3)] == [(names, [])] * 3
    # 已有完整条目时，一次整根失败沿用上一份完整条目并附本轮错误，不清空。
    _write_skill(shared, "epsilon", "d")
    skill_service.bump_public_skill_generation()
    failures.clear()
    with monkeypatch.context() as patch:
        patch.setattr(builtin_seed, "os", proxy)
        degraded = service.snapshot_for()
    assert failures and view(degraded) == (names, ["SKILL_READ_FAILED"])
    assert view(service.snapshot_for()) == (names | {"epsilon"}, [])


# LLM: Fable C3-F：根以下某个技能目录一次枚举失败(EIO)只让本轮缺该条并带 SKILL_READ_FAILED，其余技能照常；
#   该部分结果不得按健康签名缓存，可信窗内下一次调用即恢复完整清单。
# 函数用途: 锁定子目录暂时不可枚举时公开根发现可重试、不缓存部分清单。
def test_b1_c3f_transient_subdirectory_scan_error_is_retried_not_cached(home, monkeypatch, frozen_trust_window):
    shared = home.shared_skills_dir
    names = {"alpha", "beta", "gamma", "delta"}
    for name in sorted(names):
        _write_skill(shared, name, "d")
    service = _owner_service(home, "ou_c3f")
    failures: list[str] = []
    real = os.scandir
    broken = str(shared / "beta")

    # 函数用途: 只让发现期下一次列 beta 技能目录失败一次（EIO），其后恢复。
    def flaky(path=".", *args):
        if not isinstance(path, int) and os.fspath(path) == broken and not failures:
            failures.append(os.fspath(path))
            raise OSError(errno.EIO, "fixture transient io error", os.fspath(path))
        return real(path, *args)

    proxy = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith("__")})
    proxy.scandir = flaky

    # 函数用途: 返回快照里共享来源的技能名与共享来源错误码。
    def view(snapshot):
        return ({entry.name for entry in snapshot.enabled_entries() if entry.source == "shared"},
                [error.code for error in snapshot.errors if error.source == "shared"])

    with monkeypatch.context() as patch:
        patch.setattr(builtin_seed, "os", proxy)
        first = service.snapshot_for()
    assert failures and view(first) == (names - {"beta"}, ["SKILL_READ_FAILED"])
    assert [view(service.snapshot_for()) for _ in range(3)] == [(names, [])] * 3


# LLM: Astra 1 20:10：公开根在发现开始时一次 stat/lstat EIO（签名已按健康状态读完），不能被吞错的 is_dir 预判当作
#   "根缺失"返回 0 项 0 错并按健康签名缓存；须报 SKILL_READ_FAILED、不缓存，可信窗内下一次调用即恢复。
# 函数用途: 锁定公开根发现不经吞错预判，一次性根 stat 失败可重试并自动恢复。
def test_b1_public_root_stat_error_is_retried_not_cached_as_missing(home, monkeypatch, frozen_trust_window):
    shared = home.shared_skills_dir
    names = {"alpha", "beta", "gamma", "delta"}
    for name in sorted(names):
        _write_skill(shared, name, "d")
    service = _owner_service(home, "ou_root_stat")
    target = os.fspath(shared)
    armed: list[bool] = []
    fired: list[str] = []
    real_discover, real_stat, real_lstat = skill_service._discover_root, os.stat, os.lstat

    # 函数用途: 共享根发现开始时只武装一次故障（此时签名已读完）。
    def arm_then_discover(root, **kwargs):
        if os.fspath(root.path) == target and not armed:
            armed.append(True)
        return real_discover(root, **kwargs)

    # 函数用途: 生成只对共享根路径失败一次（EIO）的 stat/lstat 替身。
    def flaky(real):
        def call(path, *args, **kwargs):
            if armed and not fired and not isinstance(path, int) and os.fspath(path) == target:
                fired.append(target)
                raise OSError(errno.EIO, "fixture transient stat error", target)
            return real(path, *args, **kwargs)
        return call

    # 函数用途: 返回快照里共享来源的技能名与共享来源错误码。
    def view(snapshot):
        return ({entry.name for entry in snapshot.enabled_entries() if entry.source == "shared"},
                [error.code for error in snapshot.errors if error.source == "shared"])

    # 函数用途: 在注错窗口内取一次快照（只对共享根首次 stat/lstat 失败一次）。
    def faulted_snapshot():
        armed.clear()
        fired.clear()
        with monkeypatch.context() as patch:
            patch.setattr(skill_service, "_discover_root", arm_then_discover)
            patch.setattr(os, "stat", flaky(real_stat))
            patch.setattr(os, "lstat", flaky(real_lstat))
            return service.snapshot_for()

    first = faulted_snapshot()
    assert fired and view(first) == (set(), ["SKILL_READ_FAILED"])
    assert [view(service.snapshot_for()) for _ in range(3)] == [(names, [])] * 3
    # 已预热且公开代次切换后：故障帧沿用上一份完整条目并附本轮错误，不确认新代次；下一次健康调用恢复并确认。
    _write_skill(shared, "epsilon", "d")
    confirmed = service._public_generation
    target_generation = skill_service.bump_public_skill_generation()
    degraded = faulted_snapshot()
    assert fired and view(degraded) == (names, ["SKILL_READ_FAILED"])
    assert service._public_generation == confirmed != target_generation
    assert view(service.snapshot_for()) == (names | {"epsilon"}, [])
    assert service._public_generation == target_generation


def test_b1_private_root_edit_past_public_path_limit_invalidates_warm_cache(home, monkeypatch):
    monkeypatch.setattr(skill_service, "_PROCESS_ROOT_CACHE_MAX_PATHS", 8)
    clock = [1000.0]
    monkeypatch.setattr(skill_service, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    service = _owner_service(home, "ou_private_limit")
    ws_skills = service.workspace_root / ".agent" / "skills"
    ws_skills.mkdir(parents=True, exist_ok=True)
    for i in range(24):
        (ws_skills / f"inert-{i:02d}.txt").write_text("inert", encoding="utf-8")
    target = _write_skill(ws_skills, "zzz-live-skill", "first")

    def ws_desc() -> dict[str, str]:
        return {e.name: e.description for e in service.snapshot_for().enabled_entries() if e.source == "workspace"}

    assert ws_desc() == {"zzz-live-skill": "first"}
    clock[0] += skill_service.CACHE_TRUST_AGE_SECONDS + 5.0
    _edit_in_place(target, "later")
    assert ws_desc() == {"zzz-live-skill": "later"}


def _create_empty_files(directory: Path, count: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        os.close(os.open(directory / f"r{index:05d}", os.O_CREAT | os.O_WRONLY, 0o600))


def _assert_in_place_refresh_visible_via_skill_search(home, target: Path) -> None:
    from agent_py_agent.agent.capability.skill_search_tool import SkillSearchTool

    owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_public_limit"))
    owner_paths = home_paths_with_owner(home_paths(home.root), owner)
    workspace = owner_paths.owner_home_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    service = SkillsService(
        home_paths=owner_paths,
        workspace_root=workspace,
        policy_provider=lambda: resolve_effective_owner_policy(owner_paths),
    )
    tool = SkillSearchTool(SimpleNamespace(home_paths=owner_paths, current_skill_snapshot=service.snapshot_for))
    skill_id = f"shared:{target.parent.name}"

    assert skill_service._PROCESS_ROOT_CACHE_MAX_PATHS == 65536
    first_receipt = refresh_shared_skill_index(home)
    assert first_receipt["ok"] is True
    first = tool.execute({"action": "get", "skill_id": skill_id})
    assert first.ok is True
    assert json.loads(first.output)["content_sha256"] == service.snapshot_for().resolve(skill_id).content_sha256

    _edit_in_place(target, "v2")
    second_receipt = refresh_shared_skill_index(home)
    assert second_receipt["generation"] > first_receipt["generation"]

    second = tool.execute({"action": "get", "skill_id": skill_id})
    assert second.ok is True, second.output
    assert "description: v2" in json.loads(second.output)["body"]
    assert service._public_generation == second_receipt["generation"]
    assert "description: v2" in service.snapshot_for(force_reload=True).read_body(skill_id)


@pytest.mark.parametrize("variant", ["boundary_regular", "deep_regular_in_earlier_skill"])
def test_b1_p1_regular_resources_at_public_path_limit_do_not_stale_skill_search(home, frozen_trust_window, variant):
    shared = home.shared_skills_dir
    if variant == "boundary_regular":
        _create_empty_files(shared / "inert", 65533)
        watched = None
    else:
        _write_skill(shared, "alpha", "earlier")
        deep = shared / "alpha" / "d2" / "d3" / "d4" / "d5" / "d6" / "d7"
        _create_empty_files(deep, 65536)
        watched = deep / "r00000"
    target = _write_skill(shared, "zeta", "v1")
    _assert_in_place_refresh_visible_via_skill_search(home, target)
    if watched is not None:
        root = skill_service.SkillRoot(shared, "shared")
        before = skill_service._root_signature_part(root, {}, None, validate=True)
        watched.write_text("changed", encoding="utf-8")
        after = skill_service._root_signature_part(root, {}, None, validate=True)
        assert after != before


def test_b1_p1_hidden_resources_in_earlier_skill_do_not_exhaust_discovery_budget(home, frozen_trust_window):
    shared = home.shared_skills_dir
    _write_skill(shared, "alpha", "earlier")
    hidden = shared / "alpha" / ".hidden"
    _create_empty_files(hidden, 65536)
    target = _write_skill(shared, "zeta", "v1")
    _assert_in_place_refresh_visible_via_skill_search(home, target)
    root = skill_service.SkillRoot(shared, "shared")
    before = skill_service._root_signature_part(root, {}, None, validate=True)
    (hidden / "r00000").write_text("changed", encoding="utf-8")
    after = skill_service._root_signature_part(root, {}, None, validate=True)
    assert after != before
