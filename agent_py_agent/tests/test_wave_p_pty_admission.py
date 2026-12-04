"""PTY 生命周期的确定性交错与实际终端输入输出。"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import agents_source_processes as sources
from agent_py_agent.agent.capability.agents_source_contract import AgentsContractError
from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.tests.test_agents_source_repository import choose

pytestmark = pytest.mark.skipif(os.name == "nt", reason="stdlib pty is POSIX-only")


@pytest.fixture(params=["local/main", "providers/feishu/users/pty-test"])
def owners(request, tmp_path, monkeypatch):
    root = tmp_path.resolve() / "data"
    names = ("local/main", "providers/feishu/users/pty-test")
    repositories = []
    for name in (request.param, next(name for name in names if name != request.param)):
        home = root / "owners" / name
        home.mkdir(parents=True)
        (home / "AGENTS.md").write_text("# 工作约定\n", encoding="utf-8")
        repositories.append(AgentsSourceRepository(
            owner=name, owner_home=home,
            path_policy=PathAccessPolicy.from_values(mode="full", agent_home_root=root),
        ))
    # 仅替换平台沙箱命令，仍走原 Popen、PTY 文件描述符和进程树回收。
    monkeypatch.setattr(pty, "_sandbox_exec", lambda *args, **kwargs: (["/bin/cat"], False))
    registry = pty.PtySessionRegistry()
    try:
        yield registry, *repositories
    finally:
        registry.clear()


def _change_target(repo):
    target = repo.owner_home / "new-rules.txt"
    target.write_text("# 新约定\n", encoding="utf-8")
    return target


def _hold_platform_spawn(monkeypatch, entered, release):
    original = pty.SpawnPopen._execute_child

    def hold(self, *args, **kwargs):
        entered.set()
        assert release.wait(8)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pty.SpawnPopen, "_execute_child", hold)


@pytest.mark.parametrize("operation", ["write", "read"])
def test_idle_claim_rechecks_read_and_write_admissions(owners, monkeypatch, operation):
    registry, first, second = owners
    retiring = registry.start("cat", first.owner_home, first.owner_home)
    active = registry.start("cat", second.owner_home, second.owner_home)
    active.append(b"buffered")
    moment = time.time() + 120
    for session in (retiring, active):
        with session.io_condition:
            session.idle_timeout_seconds = 60
            session.last_active_at = moment - 180
    generation = active.activity_generation
    entered, release = threading.Event(), threading.Event()
    original = registry.close

    def hold(session_id, *args, **kwargs):
        if session_id == retiring.session_id:
            entered.set()
            assert release.wait(8)
        return original(session_id, *args, **kwargs)

    monkeypatch.setattr(registry, "close", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        sweep = pool.submit(registry.sweep_idle, moment)
        try:
            assert entered.wait(5)
            with pytest.raises(pty.PtyWriteError) as refused:
                registry.write(retiring.session_id, b"no\n", retiring.access_scope)
            assert refused.value.written == 0
            if operation == "write":
                assert registry.write(active.session_id, b"yes\n", active.access_scope) is active
            else:
                assert registry.get(active.session_id, active.access_scope).read(0, 8)[0] == b"buffered"
            assert active.activity_generation > generation
        finally:
            release.set()
        assert sweep.result(timeout=8) == (retiring.session_id,)
    assert retiring.closed and not active.retiring and active.process.poll() is None


@pytest.mark.parametrize("phase", ["prepare", "popen"])
def test_other_owner_writes_and_changes_source_while_launch_waits(owners, monkeypatch, phase):
    registry, first, second = owners
    active = registry.start("cat", second.owner_home, second.owner_home)
    target = _change_target(second)
    entered, release = threading.Event(), threading.Event()
    if phase == "popen":
        _hold_platform_spawn(monkeypatch, entered, release)
    else:
        original = pty._sandbox_exec

        def hold(*args, **kwargs):
            entered.set()
            assert release.wait(8)
            return original(*args, **kwargs)

        monkeypatch.setattr(pty, "_sandbox_exec", hold)

    with ThreadPoolExecutor(max_workers=2) as pool:
        launch = pool.submit(registry.start, "cat", first.owner_home, first.owner_home)
        try:
            assert entered.wait(5)
            write = pool.submit(registry.write, active.session_id, b"isolated\n", active.access_scope)
            assert write.result(timeout=2) is active
            change = pool.submit(choose, second, target)
            assert change.result(timeout=4).revision == 1
            assert active.closed and not launch.done()
        finally:
            release.set()
        assert launch.result(timeout=8).process.poll() is None


def test_source_revision_change_during_full_access_preparation_never_executes(owners, monkeypatch):
    registry, first, second = owners
    target = _change_target(second)
    entered, release = threading.Event(), threading.Event()
    calls = []
    egress = SimpleNamespace(network_access=True, route=None, release=lambda: calls.append("release"))
    original = pty._sandbox_exec

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return original(*args, **kwargs)

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("已被换代的启动不得进入 Popen")

    monkeypatch.setattr(pty, "_sandbox_exec", hold)
    monkeypatch.setattr(pty.SpawnPopen, "_execute_child", unexpected_spawn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        launch = pool.submit(
            registry.start, "cat", first.owner_home,
            host_policy=pty.PtyHostPolicy(protected_persona_root=first.owner_home, egress_plan=egress),
        )
        try:
            assert entered.wait(5)
            assert pool.submit(choose, second, target).result(timeout=4).revision == 1
        finally:
            release.set()
        with pytest.raises(AgentsContractError, match="AGENTS_SOURCE_IDENTITY_CHANGED"):
            launch.result(timeout=8)
    assert calls == ["release"]
    assert not registry._pending_starts and not registry._sessions


@pytest.mark.parametrize("full_access", [False, True])
def test_intersecting_source_change_waits_for_original_process_registration(owners, monkeypatch, full_access):
    registry, first, second = owners
    changed = second if full_access else first
    target = _change_target(changed)
    entered, release = threading.Event(), threading.Event()
    waiting = threading.Event()
    _hold_platform_spawn(monkeypatch, entered, release)
    intersecting = sources._intersecting_admissions

    def observe(holders, scope):
        current = intersecting(holders, scope)
        if current and holders is sources._admissions:
            waiting.set()
        return current

    monkeypatch.setattr(sources, "_intersecting_admissions", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        launch = pool.submit(
            registry.start, "cat", first.owner_home, None if full_access else first.owner_home,
            host_policy=pty.PtyHostPolicy(protected_persona_root=first.owner_home),
        )
        try:
            assert entered.wait(5)
            change = pool.submit(choose, changed, target)
            assert waiting.wait(5)
            assert changed.configuration().revision == 0
            assert not change.done()
        finally:
            release.set()
        session = launch.result(timeout=8)
        if full_access:
            with pytest.raises(AgentsContractError, match="cross_owner_resource"):
                change.result(timeout=8)
            assert changed.configuration().revision == 0
            assert session.process.poll() is None
        else:
            assert change.result(timeout=8).revision == 1
            assert session.closed and session.termination.confirmed
