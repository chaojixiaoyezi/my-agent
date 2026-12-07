# LLM: 只用隔离临时宿主根；本地受管用户、飞书个人与飞书群走同一人格治理与执行器审批链，不打桩领域服务。
# 模块用途: 验证管理员跨 owner 人格读写、强制本人一键确认与范围/路径安全边界。
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.capability.persona_repository import (
    PersonaMutationRequest,
    PersonaRepository,
)
from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    build_tool_approval_request,
    plugin_gate_required,
)
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.tooling import admin_controls_tool as admin_module
from agent_py_agent.agent.tooling._filesystem_edit import EditFileTool
from agent_py_agent.agent.tooling._filesystem_patch import ApplyPatchTool
from agent_py_agent.agent.tooling._filesystem_read import FileSystemAccessOptions
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool, WriteFileToolOptions
from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.user_space.approval_mode import (
    autonomous_tool_decision,
    execute_approval_mode_operation,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_user_governance import (
    ManagedUserGovernanceService,
    ManagedUserScopeDeniedError,
    resolve_managed_persona_owner,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    runtime_snapshot_for_tools,
)

_OPEN_ID = "ou_persona_user_001"
_CHAT_ID = "oc_persona_group_001"
_LOGIN = "zhang.san"
_FEISHU_USER = f"providers/feishu/users/{_OPEN_ID}"
_FEISHU_GROUP = f"providers/feishu/groups/{_CHAT_ID}"
# 目标写法 -> 规范 owner_id；覆盖本地三种写法、飞书 open_id/登录账号名与飞书群。
_TARGETS = {
    "alice": "local/alice", "local/alice": "local/alice", "local/users/alice": "local/alice",
    _FEISHU_USER: _FEISHU_USER, _LOGIN: _FEISHU_USER, _FEISHU_GROUP: _FEISHU_GROUP,
}
_PROVIDERS = (_FEISHU_USER, _FEISHU_GROUP)
_APPROVED = SimpleNamespace(human_approval_check=lambda: None)


@pytest.fixture
def fx(tmp_path, monkeypatch):
    root = (tmp_path / "host").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(root))
    LocalUserLifecycle(LocalUserStore(root)).create("alice", idempotency_key="persona_alice_0001")
    homes = {"local/alice": LocalUserStore(root).owner_home("alice"),
             _FEISHU_USER: ensure_owner_home(root, OwnerIdentity.provider_user("feishu", _OPEN_ID)),
             _FEISHU_GROUP: ensure_owner_home(root, OwnerIdentity.provider_group("feishu", _CHAT_ID))}
    SessionLockStore(root / "session_lock/private_chat_locks.db").write_credentials(
        _OPEN_ID, login_username=_LOGIN, password_hash="fixture-private-hash")
    admin_home = home_paths_with_owner(home_paths(root), resolve_owner_home(root, OwnerIdentity.local_main()))
    admin_home.owner_home_dir.mkdir(parents=True, exist_ok=True)
    tool = AdminControlsTool(SimpleNamespace(home_paths=admin_home))
    return SimpleNamespace(root=root, homes=homes, admin_home=admin_home, tool=tool,
                           service=ManagedUserGovernanceService(root))


def _report(outcome):
    return json.loads(outcome.output)


def _set(fx, target, **fields):
    return fx.tool.execute_scoped({"action": "set_user_persona", "target_owner_id": target, **fields}, _APPROVED)


def _age(path):
    # 让人格读缓存真正命中（离开2秒可信窗口），再证明管理员原子替换后下一次读取即见新正文。
    old = time.time() - 30
    os.utime(path, (old, old))


def _snapshot(root):
    # 只读加载会建原文件锁、SQLite 只读打开会建 -shm 旁文件；它们不是业务写入，比较时排除。
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")
                  if not path.name.endswith((".lock", "-shm", "-wal")) and path.name != "session_lock")


# ---------- 1. 本地/飞书个人/飞书群：读写、CAS、锁定、底线与即时重载 ----------

@pytest.mark.parametrize("target", list(_TARGETS))
def test_get_and_set_persona_for_every_non_admin_owner_kind(fx, target):
    owner_id = _TARGETS[target]
    home = fx.homes[owner_id]
    repository = PersonaRepository.from_owner_result(home)
    for name in ("AGENTS.md", "SOUL.md", "USER.md"):
        path = home.home_dir / name
        path.write_text(f"original {name}\n")
        _age(path)
    assert repository.load("agents").content == "original AGENTS.md\n"  # 预热缓存

    before = fx.tool.execute({"action": "get_user_persona", "target_owner_id": target})
    assert before.ok, before.output
    view = _report(before)
    assert view["target_owner_id"] == owner_id and view["revision"] == 0 and view["persona_mode"] == "user_autonomous"
    assert {view[name] for name in ("AGENTS.md", "SOUL.md", "USER.md")} == {
        "original AGENTS.md\n", "original SOUL.md\n", "original USER.md\n"}

    saved = _set(fx, target, agents_md="admin agents\n", soul_md="admin soul\n", user_md="admin user\n",
                 expected_revision=0)
    assert saved.ok, saved.output
    assert _report(saved)["revision"] == 1 and _report(saved)["owner_id"] == owner_id
    for name, text in (("AGENTS.md", "admin agents\n"), ("SOUL.md", "admin soul\n"), ("USER.md", "admin user\n")):
        assert (home.home_dir / name).read_text() == text
    fresh = PersonaRepository.from_owner_result(home)
    assert repository.load("agents").content == fresh.load("agents").content == "admin agents\n"
    assert repository.load("soul").content == "admin soul\n" and repository.load("user").content == "admin user\n"

    stale = _set(fx, target, agents_md="late writer\n", expected_revision=0)
    assert not stale.ok and stale.reported_error_code == "REVISION_CONFLICT"
    assert (home.home_dir / "AGENTS.md").read_text() == "admin agents\n"
    assert _report(fx.tool.execute({"action": "get_user_persona", "target_owner_id": owner_id}))["revision"] == 1


def test_local_governance_layout_is_unchanged_and_providers_get_their_own_subtree(fx):
    for owner_id in ("local/alice", *_PROVIDERS):
        assert _set(fx, owner_id, soul_md="admin soul\n", persona_mode="admin_locked", expected_revision=0).ok
    authority = fx.root / "data/managed_user_governance"
    assert json.loads((authority / "alice/governance_policy.json").read_text())["owner_id"] == "local/alice"
    assert (authority / "alice/persona/SOUL.md").read_text() == "admin soul\n"
    for owner_id in _PROVIDERS:
        policy = json.loads((authority / owner_id / "governance_policy.json").read_text())
        assert policy["owner_id"] == owner_id and policy["persona_mode"] == "admin_locked"
        assert (authority / owner_id / "persona/SOUL.md").read_text() == "admin soul\n"
        mirror = fx.homes[owner_id].home_dir / "config/governance_policy.json"
        assert json.loads(mirror.read_text()) == policy


@pytest.mark.parametrize("owner_id", ["local/alice", *_PROVIDERS])
def test_admin_locked_blocks_target_self_edit_of_soul_and_agents(fx, owner_id):
    home = fx.homes[owner_id]
    assert _set(fx, owner_id, agents_md="locked rules\n", persona_mode="admin_locked", expected_revision=0).ok
    repository = PersonaRepository.from_owner_result(home)
    expected = "PERSONA_CHANGE_PENDING_ADMIN_REVIEW" if owner_id.startswith("local/") else "PERSONA_LOCKED_BY_ADMIN"
    for target in ("agents", "soul"):
        with pytest.raises(HostAPIError) as caught:
            repository.mutate(PersonaMutationRequest(target=target, action="add", content="self edit",
                                                     confirmed=True, source="user_direct"))
        assert caught.value.code == expected
    source = AgentsSourceRepository(owner=owner_id, owner_home=home.home_dir,
                                    path_policy=SimpleNamespace(agent_home_root=fx.root))
    with pytest.raises(HostAPIError) as caught:
        source.write_text("self replacement", authorization=None, context=None)
    assert caught.value.code == expected
    assert (home.home_dir / "AGENTS.md").read_text() == "locked rules\n"
    if not owner_id.startswith("local/"):
        # provider 审核单仓库无批复入口：锁定时失败关闭，不留悬空审核单。
        assert not (fx.root / "data/managed_user_governance" / owner_id / "governance_reviews").exists()


def test_provider_lock_is_lifted_when_admin_restores_autonomy(fx):
    home = fx.homes[_FEISHU_USER]
    assert _set(fx, _FEISHU_USER, persona_mode="admin_locked", expected_revision=0).ok
    request = PersonaMutationRequest(target="agents", action="add", content="my own rule", confirmed=True, source="user_direct")
    with pytest.raises(HostAPIError, match="PERSONA_LOCKED_BY_ADMIN"):
        PersonaRepository.from_owner_result(home).mutate(request)
    assert _set(fx, _FEISHU_USER, persona_mode="user_autonomous", expected_revision=1).ok
    PersonaRepository.from_owner_result(home).mutate(request)
    assert "my own rule" in (home.home_dir / "AGENTS.md").read_text()


@pytest.mark.parametrize("owner_id", ["local/alice", *_PROVIDERS])
def test_admin_base_plus_user_prepends_host_authority_base(fx, owner_id):
    home = fx.homes[owner_id]
    (home.home_dir / "AGENTS.md").write_text("owner tail rules\n")
    (home.home_dir / "SOUL.md").write_text("owner soul tail\n")
    saved = _set(fx, owner_id, agents_md="ADMIN BASE RULES", soul_md="ADMIN BASE SOUL",
                 persona_mode="admin_base_plus_user", expected_revision=0)
    assert saved.ok, saved.output
    assert _report(saved)["AGENTS_ADMIN_BASE.md"] == "ADMIN BASE RULES"
    assert (home.home_dir / "AGENTS.md").read_text() == "owner tail rules\n"
    # owner 侧镜像可被篡改也不影响：基线只从宿主 authority 读取。
    (home.home_dir / "memory/AGENTS_ADMIN_BASE.md").write_text("forged base")
    repository = PersonaRepository.from_owner_result(home)
    assert repository.load("agents").content == "ADMIN BASE RULES\n\nowner tail rules\n"
    assert repository.load("soul").content == "ADMIN BASE SOUL\n\nowner soul tail\n"
    assert "ADMIN BASE" not in repository.load("user").content


@pytest.mark.parametrize("owner_id", _PROVIDERS)
def test_update_persona_tool_honours_provider_admin_lock(fx, owner_id, monkeypatch):
    from contextlib import nullcontext

    from agent_py_agent.agent.capability.persona_tool import UpdatePersonaTool
    from agent_py_agent.agent.user_space import group_authorization_context

    # 群发起人授权是独立前置门；此处视为已授权群成员，证明其后的管理员锁仍拦截。
    monkeypatch.setattr(group_authorization_context, "group_capability_guard", lambda *_a, **_k: nullcontext())
    home = fx.homes[owner_id]
    (home.home_dir / "AGENTS.md").write_text("owner rules\n")

    def run(params):
        agent = SimpleNamespace(persona_repository=PersonaRepository.from_owner_result(home), _current_run_params=None,
                                home_paths=home_paths_with_owner(home_paths(fx.root), home))
        return UpdatePersonaTool(agent).execute(params)

    # 自治时 AGENTS 只给出可复制的 /agents write 预览；锁定后不再预演正文。
    assert "self rule" in _report(run({"action": "add", "target": "agents", "content": "self rule"}))["copy_command"]
    assert _set(fx, owner_id, persona_mode="admin_locked", expected_revision=0).ok
    soul_before = (home.home_dir / "SOUL.md").read_bytes()
    agents = run({"action": "add", "target": "agents", "content": "self rule"})
    assert not agents.ok and agents.error_code == "AGENTS_WRITE_USER_ONLY"
    assert "self rule" not in agents.output
    soul = run({"action": "add", "target": "soul", "content": "self soul"})
    assert not soul.ok and "PERSONA_LOCKED_BY_ADMIN" in soul.output
    assert (home.home_dir / "SOUL.md").read_bytes() == soul_before
    assert (home.home_dir / "AGENTS.md").read_text() == "owner rules\n"


@pytest.mark.parametrize("owner_id", _PROVIDERS)
def test_provider_governance_mirror_lands_only_on_host_state_paths(fx, owner_id):
    from agent_py_agent.agent.user_space.owner_quota import _quota_host_managed

    home = fx.homes[owner_id].home_dir
    before = set(_snapshot(home))
    assert _set(fx, owner_id, agents_md="BASE", soul_md="BASE", persona_mode="admin_base_plus_user",
                expected_revision=0).ok
    created = [home / rel for rel in set(_snapshot(home)) - before if (home / rel).is_file()]
    assert {path.relative_to(home).as_posix() for path in created} >= {
        "config/governance_policy.json", "memory/AGENTS_ADMIN_BASE.md", "memory/SOUL_ADMIN_BASE.md"}
    policy = PathAccessPolicy.from_values(mode="full", agent_home_root=fx.root)
    for path in created:
        parts = path.relative_to(home).parts
        # 与本地受管用户同口径：owner 配额按宿主状态计（不当准入外篡改），基础文件工具不可写。
        assert _quota_host_managed(parts[:-1], parts[-1]), parts
        assert not policy.check_write(path).allowed, parts


@pytest.mark.parametrize("owner_id", ["local/alice", _FEISHU_USER])
def test_locked_self_edit_settles_not_started_through_runtime_operation_store(fx, owner_id, tmp_path):
    from agent_py_agent.agent.capability.persona_tool import UpdatePersonaTool
    from agent_py_agent.agent.local_storage import LocalStore

    home = fx.homes[owner_id]
    (home.home_dir / "SOUL.md").write_text("owner soul\n")
    assert _set(fx, owner_id, persona_mode="admin_locked", expected_revision=0).ok
    agent = SimpleNamespace(persona_repository=PersonaRepository.from_owner_result(home), _current_run_params=None,
                            home_paths=home_paths_with_owner(home_paths(fx.root), home))
    snapshot = runtime_snapshot_for_tools({"update_persona": UpdatePersonaTool(agent)}, run_id="self-edit-run")
    call = canonical_test_call(snapshot, "update_persona", {"action": "add", "target": "soul", "content": "self soul"},
                               call_id="self-edit", operation_id="self-edit-op", idempotency_key="self-edit-key")
    request = build_tool_approval_request(call, request_id="self-edit", round_number=1, call_index=0,
                                          description="确认人格修改", owner_id=owner_id)
    binding = request.approved_binding(ToolApprovalDecision(request.permission_id, "approved"))
    store = LocalStore(tmp_path / "operations.db", enable_fts=False)
    execution = ToolExecutor().execute(ToolExecutorRequest(
        call=call, runtime_snapshot=snapshot, workspace_root=home.home_dir, workspace_roots=(home.home_dir,),
        write_boundary={"approved_actions": [binding]}, approval_mode="auto", operation_store=store,
        operation_store_required=True, operation_owner_id=owner_id))

    result = execution.result
    local = owner_id.startswith("local/")
    assert result.handler_executed is True
    assert result.error_code == ("PERSONA_CHANGE_PENDING_ADMIN_REVIEW" if local else "PERSONA_LOCKED_BY_ADMIN")
    assert result.effect_outcome == "not_started"
    rows = store.list_tool_operations(owner_id=owner_id, run_id="self-edit-run")
    assert [row.status for row in rows] == ["failed"]
    body = json.loads(result.output)
    if local:
        review_id = body["review_id"]
        assert review_id.startswith("grv-") and result.metadata["error_details"] == {"review_id": review_id}
        assert (fx.root / "data/managed_user_governance/alice/governance_reviews" / f"{review_id}.json").is_file()
    else:
        assert "review_id" not in body and "error_details" not in result.metadata
    assert (home.home_dir / "SOUL.md").read_text() == "owner soul\n"


def _finite_quota_with_reconciled_baseline(home, *, max_disk_mb=64, files=200, size=10):
    from agent_py_agent.agent.user_space import owner_quota as quota

    policy = json.loads(home.quota_json.read_text())
    home.quota_json.write_text(json.dumps({**policy, "max_disk_mb": max_disk_mb}))
    bulk = home.home_dir / "workspace/bulk"
    bulk.mkdir(parents=True, exist_ok=True)
    for index in range(files):
        (bulk / f"f{index:04d}.txt").write_bytes(b"x" * size)
    for _ in range(200):
        if quota.reconcile_owner_quota_slice(home.home_dir, max_entries=128, max_ms=50)["complete"]:
            break
    else:
        pytest.fail("quota reconciliation did not converge")
    assert json.loads((home.home_dir / ".owner-quota-ledger.json").read_text())["dirty_since"] is None
    return quota.owner_quota_enforcer_from_policy(home.home_dir, quota_path=home.quota_json)


@pytest.mark.parametrize("fields", [
    {"soul_md": "admin soul\n", "agents_md": "admin agents\n", "user_md": "admin user\n"},
    {"soul_md": "BASE SOUL", "agents_md": "BASE AGENTS", "user_md": "admin user\n", "persona_mode": "admin_base_plus_user"},
], ids=["full_replace", "base_plus_user"])
@pytest.mark.parametrize("owner_id", ["local/alice", _FEISHU_USER])
def test_admin_persona_write_keeps_finite_quota_baseline_authoritative(fx, owner_id, fields):
    from agent_py_agent.agent.user_space import owner_quota as quota

    home = fx.homes[owner_id]
    if fields.get("persona_mode"):
        (home.home_dir / "SOUL.md").unlink(missing_ok=True)  # 底线模式补建缺失正文也是新目录项
    enforcer = _finite_quota_with_reconciled_baseline(home)
    # >128 项基线：前台有界快照读不完，下一次计费写只能靠已对账基线核验。
    assert quota._quota_baseline_exceeds(json.loads((home.home_dir / ".owner-quota-ledger.json").read_text()), 128)
    assert _set(fx, owner_id, expected_revision=0, **fields).ok
    ledger = json.loads((home.home_dir / ".owner-quota-ledger.json").read_text())
    assert ledger["dirty_since"] is None and not ledger["reservations"]
    target = home.home_dir / "workspace/next.txt"
    with enforcer.admission() as admission:
        assert admission.check([quota.OwnerQuotaChange(target, 5)]) is not None
        target.write_bytes(b"hello")
    ledger = json.loads((home.home_dir / ".owner-quota-ledger.json").read_text())
    assert ledger["dirty_since"] is None and quota._verified_quota_baseline(home.home_dir, ledger)


@pytest.mark.parametrize("owner_id", ["local/alice", _FEISHU_USER])
def test_admin_persona_write_over_quota_is_refused_before_any_change(fx, owner_id):
    home = fx.homes[owner_id]
    _finite_quota_with_reconciled_baseline(home, max_disk_mb=1, files=1, size=1024 * 1024 - 4096)
    before = {name: (home.home_dir / name).read_bytes() for name in ("SOUL.md", "AGENTS.md") if (home.home_dir / name).exists()}
    refused = _set(fx, owner_id, agents_md="x" * 65536, persona_mode="admin_locked", expected_revision=0)
    assert not refused.ok and refused.error_code == "OWNER_DISK_QUOTA_EXCEEDED"
    assert refused.effect_outcome == "not_started"
    assert {name: (home.home_dir / name).read_bytes() for name in before} == before
    view = _report(fx.tool.execute({"action": "get_user_persona", "target_owner_id": owner_id}))
    assert view["revision"] == 0 and view["persona_mode"] == "user_autonomous"
    # 拒绝后无半提交栅栏：同修订的小改动可直接成功。
    assert _set(fx, owner_id, persona_mode="admin_locked", expected_revision=0).ok


def test_ungoverned_provider_owner_keeps_original_contract_without_creating_authority(fx):
    home = fx.homes[_FEISHU_GROUP]
    before = _snapshot(fx.root)
    repository = PersonaRepository.from_owner_result(home)
    repository.load("agents")
    repository.load("soul")
    assert not (fx.root / "data/managed_user_governance/providers").exists()
    assert _snapshot(fx.root) == before


def test_provider_governance_changes_invalidate_active_full_access_source_memo(tmp_path):
    from agent_py_agent.agent.capability import agents_source_processes as sources
    from agent_py_agent.tests.test_wave_v3_h14_pty_and_source_memo import _source_config

    root = (tmp_path / "memo-root").resolve()
    main = root / "owners/local/main"
    group = root / f"owners/{_FEISHU_GROUP}"
    (root / "owners/local/users").mkdir(parents=True)
    (root / "owners/providers/feishu/users").mkdir(parents=True)
    for home in (main, group):
        _source_config(home)
    full = sources.process_source_configurations(main, full_access=True)
    # 未治理的 provider owner 不关闭整根备忘（缺治理文件按最深既有祖先印记）。
    assert sources._source_inputs_current(sources._full_access_memo.inputs)
    assert dict(full)[str(group)][-1] == 1
    service = ManagedUserGovernanceService(root)
    service.set_persona(_FEISHU_GROUP, persona_mode="admin_locked", expected_revision=0)
    assert not sources.process_source_configurations_current(full, owner_home=main, full_access=True)
    locked = sources.process_source_configurations(main, full_access=True)
    assert dict(locked)[str(group)][-1] == 0
    assert sources._source_inputs_current(sources._full_access_memo.inputs)
    service.set_persona(_FEISHU_GROUP, persona_mode="user_autonomous", expected_revision=1)
    assert not sources.process_source_configurations_current(locked, owner_home=main, full_access=True)
    assert dict(sources.process_source_configurations(main, full_access=True))[str(group)][-1] == 1


# ---------- 2. 本人一键确认：auto/Full Access 也必须确认，无绑定不执行 ----------

def _execute(fx, arguments, *, approved=(), approval_mode="ask", admin_full_access=False, owner="local/main",
             call_id="persona-call"):
    snapshot = runtime_snapshot_for_tools({"admin_controls": fx.tool}, run_id="admin-run")
    call = canonical_test_call(snapshot, "admin_controls", arguments, call_id=call_id,
                               operation_id="persona-operation", idempotency_key="persona-operation-key")
    boundary = {"approved_actions": list(approved)}
    if admin_full_access:
        boundary["foreground_admin_full_access"] = True
    return ToolExecutor().execute(ToolExecutorRequest(
        call=call, runtime_snapshot=snapshot, workspace_root=fx.root, workspace_roots=(fx.root,),
        write_boundary=boundary, approval_mode=approval_mode, admin_full_access=admin_full_access,
        operation_store_required=False, operation_owner_id=owner))


def _persona_arguments(target=_FEISHU_GROUP):
    return {"action": "set_user_persona", "target_owner_id": target, "agents_md": "# 群规则\n- 先确认需求\n",
            "expected_revision": 0}


def _human_binding(fx, call, *, owner="local/main", decision="approved"):
    request = build_tool_approval_request(call, request_id="persona-request", round_number=1, call_index=0,
                                          description="确认人格写入", require_human=True, owner_id=owner)
    assert plugin_gate_required(request)
    assert [item["decision"] for item in request.options] == ["approved", "denied"]
    return request.approved_binding(ToolApprovalDecision(request.permission_id, decision))


@pytest.mark.parametrize("mode", [("ask", False), ("auto", False), ("auto", True)])
def test_set_user_persona_always_requires_human_confirmation(fx, mode):
    approval_mode, full_access = mode
    agents = fx.homes[_FEISHU_GROUP].home_dir / "AGENTS.md"
    original = agents.read_bytes()
    pending = _execute(fx, _persona_arguments(), approval_mode=approval_mode, admin_full_access=full_access)
    assert pending.decision.status == "ask"
    assert pending.decision.reason_codes == ("APPROVAL_REQUIRED",)
    assert pending.decision.resolved_effect == "dangerous"
    assert pending.decision.evidence["human_confirmation_required"] is True
    assert not pending.result.ok and not pending.result.handler_executed
    assert agents.read_bytes() == original


@pytest.mark.parametrize("permission_mode", ["auto", "full-access"])
def test_autonomous_approval_never_answers_persona_confirmation(fx, permission_mode):
    execute_approval_mode_operation(fx.admin_home, "set", permission_mode)
    agent = SimpleNamespace(home_paths=fx.admin_home, tools=SimpleNamespace(tools={"admin_controls": fx.tool}))
    pending = _execute(fx, _persona_arguments(), approval_mode="auto")
    request = build_tool_approval_request(pending.call, request_id="persona-request", round_number=1, call_index=0,
                                          description="确认人格写入", require_human=True, owner_id="local/main")
    assert autonomous_tool_decision(agent, request) is None


def test_human_binding_executes_once_and_rejects_forged_or_stale_bindings(fx):
    agents = fx.homes[_FEISHU_GROUP].home_dir / "AGENTS.md"
    original = agents.read_bytes()
    pending = _execute(fx, _persona_arguments(), approval_mode="auto", admin_full_access=True)
    binding = _human_binding(fx, pending.call)

    forged = [dict(binding, approval_expires_at="1"),            # 过期
              dict(binding, owner_id="local/alice"),            # 他人批准
              {k: v for k, v in binding.items() if k != "human_confirmation_required"}]  # 普通自动批准
    for item in forged:
        result = _execute(fx, _persona_arguments(), approved=[item], approval_mode="auto", admin_full_access=True)
        assert not result.result.ok and not result.result.handler_executed, item
        assert agents.read_bytes() == original
    changed = _execute(fx, dict(_persona_arguments(), agents_md="换了正文"), approved=[binding], approval_mode="auto")
    assert not changed.result.ok and agents.read_bytes() == original

    approved = _execute(fx, _persona_arguments(), approved=[binding], approval_mode="auto", admin_full_access=True)
    assert approved.result.ok, approved.result.output
    assert agents.read_text() == "# 群规则\n- 先确认需求\n"
    assert _report(fx.tool.execute({"action": "get_user_persona", "target_owner_id": _FEISHU_GROUP}))["revision"] == 1


def test_handler_itself_refuses_persona_write_without_executor_proof(fx):
    agents = fx.homes[_FEISHU_USER].home_dir / "AGENTS.md"
    original = agents.read_bytes()

    def denied():
        raise PermissionError("HUMAN_RESPONSE_REQUIRED")

    for outcome in (fx.tool.execute(_persona_arguments(_FEISHU_USER)),
                    fx.tool.execute_scoped(_persona_arguments(_FEISHU_USER), SimpleNamespace()),
                    fx.tool.execute_scoped(_persona_arguments(_FEISHU_USER), SimpleNamespace(human_approval_check=denied))):
        assert not outcome.ok and outcome.error_code == "HUMAN_RESPONSE_REQUIRED"
        assert outcome.effect_outcome == "not_started"
    assert agents.read_bytes() == original


def test_approval_prompt_shows_target_action_revision_and_sanitized_preview(fx):
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import _approval_description

    body = "群成员须遵守的规则。" * 200
    arguments = {"action": "set_user_persona", "target_owner_id": _FEISHU_GROUP, "agents_md": body,
                 "soul_md": "你是谨慎的群助手。", "user_md": "[RUN_STATUS] internal marker", "expected_revision": 7}
    pending = _execute(fx, arguments)
    assert pending.decision.evidence["human_confirmation_required"] is True
    description = _approval_description(SimpleNamespace(agent=SimpleNamespace(home_paths=fx.admin_home)), 0,
                                        pending.call, require_human=True)
    head, preview = description.split("参数预览：", 1)
    for line in (f"target_owner_id: {_FEISHU_GROUP}", "action: set_user_persona", "expected_revision: 7"):
        assert line in head, description[:800]
    assert pending.call.args_hash in head
    preview = preview.split("完整参数（已净化）：", 1)[0]
    assert "你是谨慎的群助手。" in preview and body[:200] in preview
    assert f"原值 {len(body)} 字符" in preview and "sha256=" in preview and body not in preview
    # 内部运行标记整值脱敏，原参数与批准绑定不变。
    assert "[RUN_STATUS]" not in description and "（内部运行状态已省略）" in description
    assert pending.call.arguments["user_md"] == "[RUN_STATUS] internal marker"


@pytest.mark.parametrize("arguments", [
    {"action": "list_owners", "limit": 10},
    {"action": "get_user_persona", "target_owner_id": _FEISHU_GROUP},
    {"action": "set_controls", "owner_id": "local/alice", "controls": {"audit_allowed": False}},
    {"action": "create_user", "user_id": "carol", "password": "Fixture-Passw0rd"},
])
def test_other_admin_actions_do_not_prompt(fx, arguments):
    for approval_mode in ("ask", "auto"):
        result = _execute(fx, arguments, approval_mode=approval_mode, call_id=f"other-{approval_mode}")
        assert result.decision.status == "allow", (arguments, result.decision)
        assert "human_confirmation_required" not in result.decision.evidence


# ---------- 3. 负向与安全边界 ----------

@pytest.mark.parametrize("target", ["local/main", "main", "local/users/main"])
def test_admin_self_is_rejected(fx, target):
    for outcome in (fx.tool.execute({"action": "get_user_persona", "target_owner_id": target}),
                    _set(fx, target, soul_md="x")):
        assert not outcome.ok and outcome.error_code == "MANAGED_USER_SCOPE_DENIED"


@pytest.mark.parametrize("target", ["nobody", "providers/feishu/users/ou_missing", "providers/feishu/groups/oc_missing",
                                    "providers/slack/users/u_missing", "local/bob"])
def test_unregistered_owner_is_rejected_without_writes(fx, target):
    before = _snapshot(fx.root)
    for outcome in (fx.tool.execute({"action": "get_user_persona", "target_owner_id": target}),
                    _set(fx, target, agents_md="x")):
        assert not outcome.ok and outcome.error_code == "MANAGED_USER_SCOPE_DENIED", outcome.output
    assert _snapshot(fx.root) == before


@pytest.mark.parametrize("target,code", [
    ("providers/feishu/users/../groups/oc_persona_group_001", "INVALID_OWNER_IDENTITY"),
    ("providers/feishu/users/..", "INVALID_OWNER_IDENTITY"),
    ("providers/feishu/channels/oc_persona_group_001", "INVALID_OWNER_IDENTITY"),
    ("../alice", "MANAGED_USER_SCOPE_DENIED"),
    ("owners/providers/feishu/users/ou_persona_user_001", "MANAGED_USER_SCOPE_DENIED"),
    ("local/bob/../alice", "MANAGED_USER_SCOPE_DENIED"),
])
def test_traversal_shapes_are_rejected_with_structured_codes(fx, target, code):
    before = _snapshot(fx.root)
    outcome = _set(fx, target, agents_md="x")
    assert not outcome.ok and outcome.error_code == code, outcome.output
    assert _snapshot(fx.root) == before


@pytest.mark.parametrize("link", ["owner", "bucket"])
def test_symlinked_provider_owner_directory_is_rejected(fx, link):
    group = fx.homes[_FEISHU_GROUP].home_dir
    if link == "owner":
        (group.parent / "oc_linked_group").symlink_to(group, target_is_directory=True)
        target = "providers/feishu/groups/oc_linked_group"
    else:
        (fx.root / "owners/providers/linked").symlink_to(fx.root / "owners/providers/feishu", target_is_directory=True)
        target = f"providers/linked/groups/{_CHAT_ID}"
    original = (group / "AGENTS.md").read_bytes()
    with pytest.raises(ManagedUserScopeDeniedError):
        resolve_managed_persona_owner(fx.root, target)
    outcome = _set(fx, target, agents_md="through link")
    assert not outcome.ok and outcome.error_code == "MANAGED_USER_SCOPE_DENIED"
    assert (group / "AGENTS.md").read_bytes() == original
    assert not (fx.root / "data/managed_user_governance/providers").exists()


@pytest.mark.parametrize("damage", ["missing", "symlink"])
def test_registered_local_user_with_missing_or_linked_home_is_scope_denied(fx, damage):
    import shutil

    home = fx.homes["local/alice"].home_dir
    shutil.rmtree(home)
    if damage == "symlink":
        decoy = fx.root / "decoy-home"
        decoy.mkdir()
        home.symlink_to(decoy, target_is_directory=True)
    for target in ("alice", "local/alice", "local/users/alice"):
        for outcome in (fx.tool.execute({"action": "get_user_persona", "target_owner_id": target}),
                        _set(fx, target, agents_md="x")):
            assert not outcome.ok and outcome.error_code == "MANAGED_USER_SCOPE_DENIED", outcome.output
            assert outcome.effect_outcome == "not_started"
    if damage == "symlink":
        assert list((fx.root / "decoy-home").iterdir()) == []


def test_non_admin_and_subagent_callers_are_rejected(fx, monkeypatch):
    feishu_home = home_paths_with_owner(home_paths(fx.root), fx.homes[_FEISHU_USER])
    callers = [AdminControlsTool(SimpleNamespace(home_paths=feishu_home)),
               AdminControlsTool(SimpleNamespace(home_paths=fx.admin_home, tools=SimpleNamespace(owner_type="subagent")))]
    for tool in callers:
        assert not tool.availability().available
        for outcome in (tool.execute({"action": "get_user_persona", "target_owner_id": _FEISHU_GROUP}),
                        tool.execute_scoped(_persona_arguments(), _APPROVED)):
            assert not outcome.ok and outcome.error_code == "ADMIN_CONTROL_DENIED"
    monkeypatch.setattr(admin_module, "current_subagent_run_id", lambda _agent: "subagent-run-1")
    outcome = fx.tool.execute_scoped(_persona_arguments(), _APPROVED)
    assert not outcome.ok and outcome.error_code == "ADMIN_CONTROL_DENIED"
    with pytest.raises(ManagedUserScopeDeniedError):
        ManagedUserGovernanceService(fx.root, actor_owner=OwnerIdentity.provider_user("feishu", _OPEN_ID)).get_persona(
            _FEISHU_GROUP)


@pytest.mark.parametrize("owner_id", _PROVIDERS)
def test_base_file_tools_cannot_write_provider_persona_files(fx, owner_id):
    home = fx.homes[owner_id].home_dir
    admin_dir = fx.admin_home.owner_home_dir
    policy = PathAccessPolicy.from_values(mode="full", agent_home_root=fx.root)
    for name in ("AGENTS.md", "SOUL.md", "USER.md"):
        decision = policy.check_write(home / name)
        assert not decision.allowed and decision.code == "PERSONA_WRITE_REQUIRES_TOOL", name
    for name in ("AGENTS_ADMIN_BASE.md", "SOUL_ADMIN_BASE.md"):
        assert policy.check_write(home / "memory" / name).code == "PATH_HOST_STATE_WRITE_BLOCKED"
    access = FileSystemAccessOptions(path_access_mode="full", protected_persona_root=str(admin_dir))
    agents = home / "AGENTS.md"
    agents.write_text("protected original\n")
    written = WriteFileTool(admin_dir, [fx.root], WriteFileToolOptions(access_options=access)).execute(
        {"path": str(agents), "content": "tampered"})
    edited = EditFileTool(admin_dir, [fx.root], access_options=access).execute(
        {"path": str(agents), "old_string": "protected original", "new_string": "tampered"})
    patched = ApplyPatchTool(admin_dir, [fx.root], access_options=access).execute(
        {"patch": f"*** Begin Patch\n*** Update File: {agents}\n@@\n-protected original\n+tampered\n*** End Patch"})
    for outcome in (written, edited, patched):
        assert not outcome.ok and outcome.error_code == "PERSONA_WRITE_REQUIRES_TOOL", outcome.output
    assert agents.read_text() == "protected original\n"
