"""通过管理员工具驱动合成账号，两个入口使用宿主实际的线程和绑定。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_dispatch_recovery import canonical_conversation_root
from agent_py_agent.agent.user_space.totp_sso_auth import TotpSSOAuthService
from agent_py_agent.tests.test_schedule_control import _agent


@pytest.fixture(params=["tui", "feishu"])
def admin(tmp_path, request):
    agent = _agent(tmp_path)
    root = agent.home_paths.root
    store = LocalUserStore(root)
    lifecycle = LocalUserLifecycle(store)
    for uid in ("alpha", "beta"):
        lifecycle.create(uid, idempotency_key="synthetic-creation-" + uid, in_audit_group=True)
    channel = request.param
    agent.config.admin_channel_identity_enabled = True
    actor = None
    thread = agent.conversation_store.threads.get_or_create({
        "channel": channel, "channel_conversation_id": "private-one", "channel_user_id": "fixture",
        "canonical_user_id": "fixture", "owner_id": "local/main", "owner_home": str(agent.home_paths.owner_home_dir),
    })
    if channel == "feishu":
        bind_admin_channel_identity(root, channel, "fixture")
        actor = actor_from_scope(agent, SimpleNamespace(channel=channel, channel_conversation_id="private-one",
            channel_user_id="fixture"), thread.thread_id, "fixture-request")
    agent._current_run_params = RunParams(request_id="fixture-request",
        task_attributes={"conversation_thread_id": thread.thread_id}, host_channel_actor=actor,
        host_foreground_interactive=True)
    return agent, store, AdminControlsTool(agent)


def _delete(tool, **params):
    return tool.execute({"action": "delete_user", "user_id": "alpha", **params})


def test_delete_archive_credentials_receipts_alias_and_replay(admin):
    from secrets import token_hex

    agent, store, tool = admin
    user = store.get("alpha")
    root = store.root
    lifecycle = LocalUserLifecycle(store)
    lifecycle.set_password("alpha", password=token_hex(15) + "Q9!", idempotency_key="test-password-creation")
    TotpSSOAuthService(root).setup_totp("alpha")
    db = SessionLockStore(root / "session_lock/private_chat_locks.db")
    # 模拟存量重名映射，正常创建时双向互斥。
    with db._connect() as conn:
        conn.execute("INSERT INTO private_chat_locks(user_id,login_username,last_activity_at,updated_at) "
                     "VALUES ('ou_fixture','alpha',0,0)")
    db.write_credentials("ou_second", login_username="second")
    home = store.owner_home("alpha").home_dir
    (home / "workspace/preserve").write_text("synthetic")
    assert user.in_audit_group and (home / "quota.json").is_file()
    result = _delete(tool)
    assert result.ok, result.output
    report = json.loads(result.output)
    assert report["status"] == "deleted"
    archived = root / report["archive"]
    assert (archived / "workspace/preserve").read_text() == "synthetic"
    assert not home.exists() and store.get("alpha") is None and store.require_enabled("beta")
    assert not (root / "local_users_auth/alpha.json").exists()
    assert not (root / "local_users_auth/.keys/alpha.key").exists()
    assert not db.login_username("ou_fixture") and db.login_username("ou_second") == "second"
    assert {json.loads(f.read_bytes())["user_id"] for f in (root / "local_users/operations").glob("*.json")} == {"beta"}
    again = _delete(tool)
    assert again.ok and json.loads(again.output)["status"] == "already_deleted"
    assert (archived / "workspace/preserve").exists()
    lifecycle.create("alpha", idempotency_key="synthetic-second-creation")
    assert store.get("alpha").revision > report["revision"] and not (home / "workspace/preserve").exists()
    assert not _delete(tool, expected_revision=user.revision).ok and store.require_enabled("alpha")


@pytest.mark.parametrize("source", ["pending", "processing", "background", "owner_pending"])
def test_running_work_keeps_everything(admin, source):
    agent, store, tool = admin
    home = store.owner_home("alpha")
    queue = gateway_paths(agent)
    folder = {"pending": queue.inbox, "processing": queue.processing,
              "background": canonical_conversation_root(home) / "background_claims",
              "owner_pending": home.workspace_dir / "runtime/services/gateway/requests/pending"}[source]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "fixture.json").write_text(json.dumps({"owner_id": "local/alpha", "status": "running",
                                                     "cancel_requested": True}))
    before = store.read_record("alpha")
    denied = _delete(tool)
    assert not denied.ok and denied.error_code == "USER_HAS_RUNNING_WORK" and denied.effect_outcome == "not_started"
    assert all(word in denied.next_action for word in ("停用", "停止", "再删除", "保留"))
    assert store.read_record("alpha") == before and (home.home_dir / "quota.json").exists()


def test_only_live_foreground_admin_may_delete(admin):
    agent, store, tool = admin
    run = agent._current_run_params
    run.host_foreground_interactive = False
    assert _delete(tool).error_code == "ADMIN_CONTROL_DENIED"
    run.host_foreground_interactive = True
    if run.host_channel_actor:
        remove_admin_channel_identity(store.root, "feishu", "fixture")
    else:
        run.task_attributes.clear()
    assert _delete(tool).error_code == "ADMIN_CONTROL_DENIED"
    assert store.require_enabled("alpha")


def test_absent_home_and_other_queue_owner(admin):
    agent, store, tool = admin
    home = store.owner_home("alpha").home_dir
    home.rename(home.with_name("saved-externally"))
    queue = gateway_paths(agent).processing
    queue.mkdir(parents=True, exist_ok=True)
    (queue / "other.json").write_text('{"owner_id":"local/beta"}')
    result = _delete(tool)
    assert result.ok and not json.loads(result.output)["archive"] and store.get("alpha") is None


def test_replaced_home_cannot_be_archived(admin):
    _, store, tool = admin
    home = store.owner_home("alpha").home_dir
    home.rename(home.with_name("old"))
    home.mkdir()
    before = store.read_record("alpha")
    denied = _delete(tool)
    assert not denied.ok and "已被替换" in denied.output
    assert home.exists() and store.read_record("alpha") == before


@pytest.mark.parametrize("phase", ["before_move", "after_move", "before_unlink"])
def test_crash_retries_exact_archive_and_never_reenables(admin, monkeypatch, phase):
    from agent_py_agent.agent.user_space import local_user_lifecycle as module

    _, store, tool = admin
    home = store.owner_home("alpha").home_dir
    (home / "workspace/preserve").write_text("synthetic")

    class Crash(BaseException):
        pass

    move = module.os.rename

    def interrupted(*args, **kwargs):
        if args[0] != "alpha":
            return move(*args, **kwargs)
        if phase == "before_move":
            raise Crash
        move(*args, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        if phase == "before_unlink":
            unlink = module.unlink_file_beneath

            def stop(root, parts):
                if parts == ("local_users", "alpha.json"):
                    raise Crash
                unlink(root, parts)
            patch.setattr(module, "unlink_file_beneath", stop)
        else:
            patch.setattr(module.os, "rename", interrupted)
        with pytest.raises(Crash):
            _delete(tool)
    assert store.get("alpha").status == "deleting"
    assert not tool.execute({"action": "enable_user", "user_id": "alpha"}).ok
    result = _delete(tool)
    assert result.ok, result.output
    archived = store.root / json.loads(result.output)["archive"]
    assert (archived / "workspace/preserve").read_text() == "synthetic"
    assert store.get("alpha") is None


def test_queued_dispatch_blocks_deletion(admin):
    from agent_py_agent.agent.user_space.managed_user_governance import ManagedUserGovernanceService

    _, store, tool = admin
    result = ManagedUserGovernanceService(store.root).dispatch_task("local/alpha", "合成排队任务")
    assert result["status"] == "queued"
    assert _delete(tool).error_code == "USER_HAS_RUNNING_WORK"
    assert store.require_enabled("alpha")


def test_deleted_identity_never_falls_back_to_main(admin):
    from agent_py_agent.agent.gateway_parts.managed_portal import managed_portal_owner
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    _, store, tool = admin
    assert _delete(tool).ok
    with pytest.raises(HostAPIError) as info:
        managed_portal_owner(store.root, "alpha", "local")
    assert info.value.code == "USER_NOT_FOUND"


def test_managed_pin_blocks_and_idle_cache_cannot_reactivate_deleted_home(admin):
    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    agent, store, tool = admin
    pool = agent._managed_owner_pool = ManagedOwnerPool(store.root, host_options=agent.config)
    owner = store.owner_home("alpha").identity
    with pool.acquire_pinned(owner) as cached:
        assert _delete(tool).error_code == "USER_HAS_RUNNING_WORK"
        assert store.require_enabled("alpha")
    result = _delete(tool)
    assert result.ok, result.output
    assert not pool.hard_agents()
    with pytest.raises(HostAPIError):
        with pool.pin(cached):
            pytest.fail("已归档实例不得再租用")


def test_legacy_child_and_session_rows_prevent_archival_until_terminal(admin):
    _, store, tool = admin
    home = store.owner_home("alpha")
    state = home.agents_dir / "fixture/state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"status":"active"}')
    assert _delete(tool).error_code == "USER_HAS_RUNNING_WORK"
    state.write_text('{"status":"done"}')
    task = canonical_conversation_root(home) / "session_tasks/fixture.json"
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text('{"status":"running"}')
    assert _delete(tool).error_code == "USER_HAS_RUNNING_WORK"
    task.write_text('{"status":"done"}')
    result = _delete(tool)
    assert result.ok, result.output


def _stale_home(agent, store):
    from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner

    return home_paths_with_owner(agent.home_paths, store.owner_home("alpha"))


def _interrupt_delete(monkeypatch, tool, stage):
    """在正式删除流程的耐久边界中断一次，不改写账号或目录身份。"""
    method = getattr(LocalUserLifecycle, stage)

    def interrupted(self, *args, **kwargs):
        if stage != "_archive_home":
            method(self, *args, **kwargs)
        raise OSError("synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr(LocalUserLifecycle, stage, interrupted)
        failure = _delete(tool)
    assert not failure.ok and failure.error_code == "STORE_UNAVAILABLE"
    return failure


def test_stale_maintenance_cannot_recreate_deleted_home(admin, monkeypatch):
    from agent_py_agent.agent.user_space.owner_maintenance import (
        owner_maintenance_due,
        run_owner_retention_if_due,
    )
    from agent_py_agent.tests.test_gateway_owner_maintenance import _controller_for

    agent, store, tool = admin
    stale = _stale_home(agent, store)
    identity = store.owner_home("alpha").identity
    assert _delete(tool).ok
    due = owner_maintenance_due(stale.owner_home_dir)
    report = run_owner_retention_if_due(stale)
    _controller_for(agent.home_paths, monkeypatch)._run_scoped_owner(identity, 200_000, [])
    assert not due and not report.ran and not stale.owner_home_dir.exists()
    assert tool.execute({"action": "create_user", "user_id": "alpha"}).ok
    assert store.require_enabled("alpha")


def test_delete_after_due_probe_is_rechecked_before_maintenance_write(admin, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance

    agent, store, tool = admin
    stale = _stale_home(agent, store)
    due = owner_maintenance.owner_maintenance_due

    def select_then_delete(path, *, now):
        assert due(path, now=now)
        assert _delete(tool).ok
        return True

    monkeypatch.setattr(owner_maintenance, "owner_maintenance_due", select_then_delete)
    report = owner_maintenance.run_owner_retention_if_due(stale)
    assert not report.ran and not stale.owner_home_dir.exists()
    assert store.get("alpha") is None


def test_deleting_never_runs_maintenance_before_move(admin, monkeypatch):
    from agent_py_agent.agent.user_space.owner_maintenance import (
        owner_maintenance_due,
        run_owner_retention_if_due,
    )
    from agent_py_agent.tests.test_gateway_owner_maintenance import _controller_for

    agent, store, tool = admin
    home = _stale_home(agent, store)
    assert owner_maintenance_due(home.owner_home_dir)
    _interrupt_delete(monkeypatch, tool, "_archive_home")
    assert not owner_maintenance_due(home.owner_home_dir)
    assert not run_owner_retention_if_due(home).ran
    history = home.owner_scheduler_history_jsonl
    history.parent.mkdir(parents=True, exist_ok=True)
    history.touch()
    controller = _controller_for(agent.home_paths, monkeypatch)
    calls = []
    monkeypatch.setattr(controller, "_advance_scheduler_history", lambda home: calls.append(home))
    controller._run_scoped_owner(store.owner_home("alpha").identity, 200_000, [])
    assert not calls and not (home.owner_data_dir / "maintenance.json").exists()
    assert _delete(tool).ok


def test_after_move_retry_preserves_original_and_late_directory(admin, monkeypatch):
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    agent, store, tool = admin
    stale = _stale_home(agent, store)
    home = stale.owner_home_dir
    (home / "workspace/original").write_text("original")
    _interrupt_delete(monkeypatch, tool, "_purge_login")
    assert store.get("alpha").status == "deleting" and not home.exists()
    report = run_owner_retention_if_due(stale)
    # 也要能接手旧代码已经留下的同名迟到目录，不能覆盖原归档。
    home.mkdir(exist_ok=True)
    (home / "late").write_text("late")
    result = _delete(tool)
    assert result.ok, result.output
    original = store.root / json.loads(result.output)["archive"]
    late, = original.parent.glob(original.name + "-late-*")
    assert (original / "workspace/original").read_text() == "original"
    assert (late / "late").read_text() == "late" and not report.ran
    assert not home.exists() and store.get("alpha") is None
    assert json.loads(_delete(tool).output)["archive"] == str(original.relative_to(store.root))


def test_torn_unrelated_operation_is_counted_not_erased(admin):
    _, store, tool = admin
    operations = store.root / "local_users/operations"
    broken, = [f for f in operations.glob("*.json") if json.loads(f.read_bytes())["user_id"] == "beta"]
    broken.write_bytes(b"{")
    result = _delete(tool)
    assert result.ok, result.output
    assert json.loads(result.output)["operation_files_skipped"] == 1
    assert json.loads(_delete(tool).output)["operation_files_skipped"] == 1
    assert store.require_enabled("beta") and store.get("alpha") is None
    assert broken.read_bytes() == b"{" and list(operations.glob("*.json")) == [broken]


def test_v1_deleting_record_is_readable_as_suspended(admin, monkeypatch):
    _, store, tool = admin
    _interrupt_delete(monkeypatch, tool, "_archive_home")
    disk = json.loads((store.root / "local_users/alpha.json").read_bytes())
    assert disk["schema"] == "local-user.v1" and disk["user"]["status"] == "disabled"
    assert {row.user_id: row.status for row in store.list_users()} == {"alpha": "deleting", "beta": "enabled"}
    assert _delete(tool).ok


def test_delete_recovery_hints_are_actionable_and_revision_bound(admin, monkeypatch):
    _, store, tool = admin
    failed = _interrupt_delete(monkeypatch, tool, "_archive_home")
    reply = json.loads(failed.output)
    assert reply["error"]["retryable"] and failed.effect_outcome == "unknown"
    assert "继续删除" in reply["next_action"] and "修订" in reply["next_action"]
    stale = _delete(tool, expected_revision=store.get("alpha").revision + 1)
    assert stale.error_code == "REVISION_CONFLICT" and "修订" in stale.next_action and "核对" in stale.next_action
    assert _delete(tool).ok


def test_create_explains_unregistered_home_without_adopting_it(admin):
    _, store, tool = admin
    home = store.owner_home("orphan").home_dir
    home.mkdir()
    result = tool.execute({"action": "create_user", "user_id": "orphan"})
    assert not result.ok and result.error_code == "USER_UNMANAGED"
    assert "目录" in result.next_action and "未登记" in result.next_action and "换" in result.next_action
    assert store.get("orphan") is None and home.is_dir()


def test_feishu_mapping_change_survives_interruption_before_receipt(admin, monkeypatch):
    _, store, tool = admin
    db = SessionLockStore(store.root / "session_lock/private_chat_locks.db")
    with db._connect() as conn:
        conn.execute("INSERT INTO private_chat_locks(user_id,login_username,last_activity_at,updated_at) "
                     "VALUES ('ou_fixture','alpha',0,0)")
    _interrupt_delete(monkeypatch, tool, "_purge_operations")
    assert not db.login_username("ou_fixture")
    result = _delete(tool)
    assert result.ok and json.loads(result.output)["feishu_login_mapping_cleared"] is True
    assert json.loads(_delete(tool).output)["feishu_login_mapping_cleared"] is True


def test_disable_drain_then_delete_via_admin_and_ordinary_queue(admin, monkeypatch):
    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _process_claimed_gateway_request_path,
    )
    from agent_py_agent.tests.test_mega_business_api_actions import native_request

    agent, store, tool = admin
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    monkeypatch.setattr(http, "post_json", lambda *_: pytest.fail("停用后未开始的回合不能请求模型"))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        status, _, response = native_request((server, agent), "POST", "/ask", {
            "goal": "合成任务", "conversation_id": "fixture", "metadata": {"message_id": "fixture-message"},
        }, user="alpha", headers={"X-Channel": "local", "X-Conversation-Id": "fixture"})
        assert status == 202
        blocked = _delete(tool)
        assert blocked.error_code == "USER_HAS_RUNNING_WORK" and "停用" in blocked.next_action
        assert tool.execute({"action": "disable_user", "user_id": "alpha"}).ok
        assert store.get("alpha").status == "disabled"
        request_id = json.loads(response)["request_id"]
        claim = claim_request(paths, paths.inbox / (request_id + ".json"))
        assert claim and _process_claimed_gateway_request_path(agent, paths, claim.path, claim.lease_owner, claim=claim)
        assert not claim.path.exists()
        assert _delete(tool).ok and store.get("alpha") is None
    finally:
        server.stop()


@pytest.mark.parametrize("home_present", [True, False], ids=["original-home", "no-home"])
def test_previous_enabled_snapshot_keeps_pending_deletion_on_read(tmp_path, home_present):
    from agent_py_agent.agent.plugin_host.errors import HostAPIError
    from agent_py_agent.agent.user_space.local_user_store import LocalUser

    store = LocalUserStore(tmp_path)
    uid = "fixture"
    home = store.owner_home(uid).home_dir
    if home_present:
        home.mkdir(parents=True)
    source = store.directory_identity(("owners", "local", uid)) if home_present else [12, 34]
    initial = LocalUser(uid, "enabled", 1, "示例", "t0", "t0", 1).to_dict()
    pending = {"key": "a" * 32, "source": source}
    record = {"schema": "local-user.v1", "user": {**initial, "revision": 3},
              "provision": {"phase": "committed", "operation_id": "fixture-op", "home_identity": source},
              "operations": {"fixture-op": initial}, "deletion": pending}
    path = tmp_path / "local_users" / f"{uid}.json"
    path.parent.mkdir()
    original = json.dumps(record).encode()
    path.write_bytes(original)

    user, = store.list_users()
    assert (user.user_id, user.status, user.revision) == (uid, "deleting", 3)
    assert store.read_record(uid)["deletion"] == pending
    with pytest.raises(HostAPIError) as refused:
        store.require_enabled(uid)
    assert (refused.value.code, refused.value.status) == ("USER_DISABLED", 403)
    assert path.read_bytes() == original and home.exists() is home_present
    assert not (path.parent / "archive").exists()


def test_deletion_retry_hides_exception_type_from_public_text(monkeypatch):
    from agent_py_agent.agent.gateway_parts import users_control_service
    from agent_py_agent.agent.tooling.admin_controls_tool import _user_control
    from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserDeletionIncomplete

    error = LocalUserDeletionIncomplete(7, "OSError")

    def incomplete(*args, **kwargs):
        raise error

    monkeypatch.setattr(users_control_service, "delete_local_user", incomplete)
    result = _user_control(SimpleNamespace(home_paths=None), {"action": "delete_user", "user_id": "fixture"})
    assert not result.ok and result.error_code == "STORE_UNAVAILABLE" and result.effect_outcome == "unknown"
    assert "OSError" not in result.output + result.next_action + str(error)
    reply = json.loads(result.output)
    assert reply["error"]["retryable"] and reply["error"]["expected_revision"] == 7
    assert reply["error"]["message"] == reply["next_action"] == result.next_action
    assert "清理" in result.next_action and "继续删除" in result.next_action and "7" in result.next_action
    assert error.exception_type == "OSError"
