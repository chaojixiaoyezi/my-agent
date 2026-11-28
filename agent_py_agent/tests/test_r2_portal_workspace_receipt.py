"""显式门户工作区的目录身份与持久线程提交边界。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.workspace_scope import GatewayWorkspaceScopeError
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def _agent(tmp_path, identity=None, *, access="workspace-write"):
    root = tmp_path / "my-agent"
    owner = ensure_owner_home(root, identity)
    home = home_paths_with_owner(home_paths(root), owner)
    return SimpleNamespace(
        home_paths=home,
        root=home.owner_home_dir / "workspace",
        config=SimpleNamespace(
            access_mode=access, my_agent_owner_provider=home.owner_provider, my_agent_owner_kind=home.owner_kind,
        ),
    )


def _ask(cwd, *roots):
    return {"workspace": {"cwd": str(cwd), "roots": [str(root) for root in roots]}}


def _thread_request(agent, cwd):
    return {
        "channel": "chat", "channel_user_id": "local-cli", "canonical_user_id": "local-agent",
        "channel_conversation_id": "portal", "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(cwd),
        "runtime_workspace_roots": (str(cwd),),
    }


def test_workspace_receipt_rejects_replaced_root_with_same_path(tmp_path):
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        prepare_gateway_workspace_receipt,
        revalidate_gateway_workspace_receipt,
    )

    agent = _agent(tmp_path)
    project, other = agent.root / "project", agent.root / "other"
    project.mkdir()
    other.mkdir()
    record = prepare_gateway_workspace_receipt(agent, _ask(project, project, other))
    assert (record["workspace_path"], record["workspace_roots"]) == (str(project), [str(project), str(other)])
    assert revalidate_gateway_workspace_receipt(agent, record) == record
    other.rename(agent.root / "old-other")
    other.mkdir()
    with pytest.raises(GatewayWorkspaceScopeError, match="目录身份已变化"):
        revalidate_gateway_workspace_receipt(agent, record)


def test_workspace_receipt_detects_retargeted_declaration(tmp_path):
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        prepare_gateway_workspace_receipt,
        revalidate_gateway_workspace_receipt,
    )

    agent = _agent(tmp_path)
    first, second, alias = (agent.root / name for name in ("first", "second", "alias"))
    first.mkdir()
    second.mkdir()
    alias.symlink_to(first, target_is_directory=True)
    request = _ask(alias, agent.root)
    record = prepare_gateway_workspace_receipt(agent, request)
    assert record["workspace_path"] == str(first)
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    with pytest.raises(GatewayWorkspaceScopeError, match="偏离受理"):
        revalidate_gateway_workspace_receipt(agent, record, request=request)


def test_managed_personal_workspace_never_uses_a_broader_owner_root(tmp_path):
    from agent_py_agent.agent.gateway_parts.workspace_scope import prepare_gateway_workspace_receipt

    agent = _agent(tmp_path, OwnerIdentity.local_user("portal-user"))
    sibling = ensure_owner_home(agent.home_paths.root, OwnerIdentity.local_user("other-user"))
    project = agent.root / "project"
    project.mkdir()
    before = list(agent.root.iterdir())
    record = prepare_gateway_workspace_receipt(agent, _ask(project, agent.root), managed_personal=True)
    assert record["workspace_path"] == str(project)
    for target in (
        agent.home_paths.owner_home_dir, agent.home_paths.owner_home_dir / "data",
        sibling.home_dir / "workspace", project / "missing",
    ):
        with pytest.raises(GatewayWorkspaceScopeError):
            prepare_gateway_workspace_receipt(agent, _ask(target), managed_personal=True)
    assert list(agent.root.iterdir()) == before
    agent.config.my_agent_owner_provider = "web"
    with pytest.raises(GatewayWorkspaceScopeError):
        prepare_gateway_workspace_receipt(agent, _ask(project), managed_personal=True)


def test_workspace_reuse_rechecks_current_thread_inside_bind_commit(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        prepare_gateway_workspace_receipt,
        require_gateway_workspace_thread,
    )

    agent = _agent(tmp_path)
    project, moved = agent.root / "project", agent.root / "moved"
    project.mkdir()
    moved.mkdir()
    threads = ConversationStore(agent.home_paths.owner_home_dir / "conversations").threads
    request = _thread_request(agent, project)
    thread = threads.get_or_create(request)
    record = prepare_gateway_workspace_receipt(agent, _ask(project), thread=thread)
    loaded, resume = Event(), Event()
    original = threads._bind_existing

    def pause_before_bind(*args, **kwargs):
        loaded.set()
        assert resume.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(threads, "_bind_existing", pause_before_bind)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            threads.get_or_create, request,
            validate_existing=lambda latest: require_gateway_workspace_thread(record, latest),
        )
        try:
            assert loaded.wait(30)
            authorized = threads.switch_workspace(thread.thread_id, str(moved), expected_revision=thread.revision)
            thread_path = threads.storage.thread_path(thread.thread_id)
            expected = thread_path.read_bytes()
            binding_before = threads.storage.bindings_path.read_bytes()
        finally:
            resume.set()
        with pytest.raises(GatewayWorkspaceScopeError, match="线程工作目录"):
            future.result(timeout=30)
    assert thread_path.read_bytes() == expected
    assert threads.storage.bindings_path.read_bytes() == binding_before
    assert threads.require(thread.thread_id).cwd == authorized.cwd == str(moved)


def test_explicit_thread_activity_refuses_stale_workspace_before_write(tmp_path):
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        prepare_gateway_workspace_receipt,
        require_gateway_workspace_thread,
    )

    agent = _agent(tmp_path)
    project, moved = agent.root / "project", agent.root / "moved"
    project.mkdir()
    moved.mkdir()
    threads = ConversationStore(agent.home_paths.owner_home_dir / "conversations").threads
    thread = threads.get_or_create(_thread_request(agent, project))
    record = prepare_gateway_workspace_receipt(agent, _ask(project), thread=thread)
    threads.switch_workspace(thread.thread_id, str(moved), expected_revision=thread.revision)
    path = threads.storage.thread_path(thread.thread_id)
    before = path.read_bytes()
    with pytest.raises(GatewayWorkspaceScopeError, match="线程工作目录"):
        threads.record_user_activity(
            thread.thread_id, request_id="portal-attempt",
            validate=lambda latest: require_gateway_workspace_thread(record, latest),
        )
    assert path.read_bytes() == before


def test_admin_workspace_policy_keeps_existing_external_project(tmp_path):
    from agent_py_agent.agent.gateway_parts.workspace_scope import prepare_gateway_workspace_receipt

    agent = _agent(tmp_path)
    project = tmp_path / "external-project"
    project.mkdir()
    assert prepare_gateway_workspace_receipt(agent, {}) is None
    receipt = prepare_gateway_workspace_receipt(agent, _ask(project))
    assert Path(receipt["workspace_path"]) == project


def test_workspace_reuse_rejects_different_roots_before_mutating_canonical_thread(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        prepare_gateway_workspace_receipt,
        require_gateway_workspace_thread,
    )

    agent = _agent(tmp_path)
    project = agent.root / "project"
    project.mkdir()
    threads = ConversationStore(agent.home_paths.owner_home_dir / "conversations").threads
    request = _thread_request(agent, project)
    thread = threads.get_or_create(request)
    record = prepare_gateway_workspace_receipt(agent, _ask(project, agent.root))
    path = threads.storage.thread_path(thread.thread_id)
    before = path.read_bytes()

    def must_not_bind(*_args, **_kwargs):
        pytest.fail("不匹配的线程不能进入绑定写入")

    monkeypatch.setattr(threads, "_bind_existing", must_not_bind)
    with pytest.raises(GatewayWorkspaceScopeError, match="线程工作目录"):
        threads.get_or_create(request, validate_existing=lambda latest: require_gateway_workspace_thread(record, latest))
    assert path.read_bytes() == before
