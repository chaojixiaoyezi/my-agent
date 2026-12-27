"""按真实路径查询次数验证人格权限、工具根和任务投影，计数窗口不含造数。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability._agents_contract_fields import AgentsContractError
from agent_py_agent.agent.capability.agents_source_host import build_agents_source_repository
from agent_py_agent.agent.capability.persona_repository import PersonaRepository
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.path_access_policy import DEFAULT_DANGEROUS_PATH_ROOTS, PathAccessPolicy
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_watch = threading.local()


# 函数用途: 系统审计补齐内置 open 和目录枚举，os.open 由包装器单计。
def _audit(event, args):
    if (event in {"os.scandir", "os.listdir", "sqlite3.connect"} or
            (event == "open" and args[1] is not None)) and hasattr(_watch, "calls"):
        _watch.calls[event] += 1


# 函数用途: 仅在运行本文件时注册审计函数，收集其它单测时不安装。
@pytest.fixture(scope="module", autouse=True)
def audit_window():
    sys.addaudithook(_audit)


# 函数用途: 仅在被测线程、被测操作内计数，保持 dir_fd 等系统能力判断。
@contextmanager
def _count_calls(monkeypatch):
    calls = Counter()
    original_stat, original_lstat, original_open, original_link = os.stat, os.lstat, os.open, os.readlink

    # 函数用途: 统计跟随和不跟随链接的查询。
    def counted_stat(path, *, dir_fd=None, follow_symlinks=True):
        if hasattr(_watch, "calls"):
            calls["stat"] += 1
        return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    # 函数用途: 统计逐级解析和链接检查。
    def counted_lstat(path, *, dir_fd=None):
        if hasattr(_watch, "calls"):
            calls["lstat"] += 1
        return original_lstat(path, dir_fd=dir_fd)

    # 函数用途: 统计目录、文件和只取名字的打开。
    def counted_open(path, flags, mode=0o777, *, dir_fd=None):
        if hasattr(_watch, "calls"):
            calls["os.open"] += 1
        return original_open(path, flags, mode, dir_fd=dir_fd)

    # 函数用途: 统计链接和内核句柄路径查询。
    def counted_link(path, *, dir_fd=None):
        if hasattr(_watch, "calls"):
            calls["readlink"] += 1
        return original_link(path, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        wrappers = {original_stat: counted_stat, original_lstat: counted_lstat,
                    original_open: counted_open, original_link: counted_link}
        for attr in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            supported = getattr(os, attr)
            patch.setattr(os, attr, supported | {wrappers[key] for key in supported if key in wrappers})
        for original, wrapped in wrappers.items():
            patch.setattr(os, original.__name__, wrapped)
        _watch.calls = calls
        try:
            yield calls
        finally:
            del _watch.calls


# 函数用途: 两类使用者都保留旧任务链接和一条坏记录，新增操作用同一份真实目录布局。
@pytest.fixture(scope="module", params=["local", "feishu"])
def homes(request, tmp_path_factory):
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_ask"))
    pair = []
    for count in (200, 2_000):
        root = tmp_path_factory.mktemp(f"ask-{request.param}-{count}").resolve() / "home"
        home = home_paths_with_owner(home_paths(root), ensure_owner_home(root, identity))
        storage = ConversationStorage(home.owner_home_dir / "conversations", initialize=False)
        storage.tasks_dir.mkdir(exist_ok=True, parents=True)
        for number in range(count):
            link = ThreadTaskLink("history", f"closed-{number}", "历史记录", status="completed")
            storage.task_path(link.task_id).write_text(json.dumps(link.to_dict()), encoding="utf-8")
        storage.task_path("damaged").write_bytes(b"{")
        pair.append(home)
    return pair


# 函数用途: 原宿主装配实时授权，配置无网络依赖。
def _repository(home, roots):
    config = SimpleNamespace(access_mode="workspace-write", path_access_mode="normal",
                             path_dangerous_roots=roots, agents_source_enabled=True)
    repository = PersonaRepository.from_home_paths(home)
    repository.agents_source = build_agents_source_repository(SimpleNamespace(home_paths=home, config=config))
    return repository


# 函数用途: 限制每次操作总次数，历史放大十倍也只允许很小的固定差异。
def _bounded(name, totals, limit):
    print(name, totals)
    assert max(totals) <= limit
    assert totals[1] <= totals[0] + 5


# 函数用途: 冻结前后均核对真实权限和完整路径，同一步内重复核对不再遍历所有根。
def test_persona_policy_calls(homes, monkeypatch):
    totals = []
    for home in homes:
        base = home.root.parent / "system"
        base.mkdir()
        monkeypatch.setenv("HOME", str(base))
        repository = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS)
        source = repository.agents_source
        home.owner_agents_md.write_text("按原文处理。", encoding="utf-8")
        with step_looks.one_step():
            assert repository.load("agents").content == "按原文处理。"
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            doc = repository.load("agents")
            assert doc.content == "按原文处理。"
            source.require_active_permission(doc.agents_source_metadata)
            totals.append(calls.total())
        print(home.owner_id, calls)
    _bounded("本地来源加载和消费", totals, 160)


# 函数用途: 由独立进程就地修改授权，坏权限拒绝后在新步骤和新仓库中恢复。
def test_policy_changes_and_paths(homes, monkeypatch):
    for home in homes:
        owner = home.owner_home_dir
        other = home.root / "owners/local/peer"
        other.mkdir(parents=True)
        blocked, moved = home.root.parent / "denied", home.root.parent / "moved"
        blocked.mkdir()
        monkeypatch.setenv("HOME", str(home.root.parent))
        workspace = home.owner_workspace_dir
        workspace.mkdir(exist_ok=True)
        (workspace / "escape").symlink_to(other, target_is_directory=True)
        (workspace / "inside").symlink_to(owner, target_is_directory=True)
        (workspace / "dangling").symlink_to(other / "missing")
        config = home.root / "config" / "synth.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_bytes(b"{}")
        alias = workspace / "alias"
        os.link(config, alias)
        source = _repository(home, (blocked,)).agents_source
        table = [
            (workspace / "missing", ""),
            (workspace / "inside/AGENTS.md", ""),
            (workspace / "../SOUL.md", ""),
            (workspace / "escape/file", "PATH_CROSS_OWNER_BLOCKED"),
            (workspace / "escape/../peer/file", "PATH_CROSS_OWNER_BLOCKED"),
            (workspace / "dangling", "PATH_CROSS_OWNER_BLOCKED"),
            (other / "doc", "PATH_CROSS_OWNER_BLOCKED"),
            (owner / "Data/Plugins/p", "PATH_HOST_MANAGED_STORE_BLOCKED"),
            (home.root / "admin_grants/a", "PATH_ADMIN_GRANTS_BLOCKED"),
            (home.root / "shared/demo", ""),
            (blocked / "a", "PATH_OWNER_SCOPE_BLOCKED"),
        ]
        original = home.owner_permissions_json.read_bytes()
        with step_looks.one_step():
            for policy in (source.path_policy, source.path_policy):
                assert policy.dangerous_roots[0] == blocked
                for path, code in table:
                    answer = policy.check(path)
                    assert (answer.allowed, answer.code) == (not code, code), (path, answer)
                assert policy.check_write(alias).code == "PATH_HOST_CONFIG_WRITE_BLOCKED"
            assert not PathAccessPolicy.from_values(dangerous_roots=[blocked], agent_home_root=home.root).check(blocked / "a").allowed
        blocked.rename(moved)
        blocked.symlink_to(moved, target_is_directory=True)
        with step_looks.one_step():
            assert source.path_policy.dangerous_roots[0] == moved
            policy = PathAccessPolicy.from_values(dangerous_roots=[blocked], agent_home_root=home.root)
            assert policy.check(moved / "a").code == "PATH_DANGEROUS_ROOT_BLOCKED"
        declared = home.root.parent / "updated-policy"
        declared.mkdir()
        revised = json.loads(original)
        revised["filesystem"]["dangerous_paths"] = [str(declared)]
        subprocess.run([sys.executable, "-I", "-c",
                        "import pathlib, sys; p=pathlib.Path(sys.argv[1]); t=p.with_suffix('.new'); "
                        "t.write_bytes(sys.stdin.buffer.read()); t.replace(p)",
                        str(home.owner_permissions_json)], input=json.dumps(revised).encode(), check=True)
        with step_looks.one_step():
            assert source.path_policy.dangerous_roots == (moved, declared)
            for path, code in table:
                answer = source.path_policy.check(path)
                assert (answer.allowed, answer.code) == (not code, code), (path, answer)
        subprocess.run([sys.executable, "-I", "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'{')",
                        str(home.owner_permissions_json)], check=True)
        with step_looks.one_step(), pytest.raises(AgentsContractError) as denied:
            source.require_permission(source._default_configuration())
        assert denied.value.code == "AGENTS_SOURCE_PERMISSION_REVOKED"
        home.owner_permissions_json.write_bytes(original)
        with step_looks.one_step():
            fresh = _repository(home, (blocked,)).agents_source
            fresh.require_permission(fresh._default_configuration())
            assert fresh.path_policy.dangerous_roots[0] == moved
            assert declared not in fresh.path_policy.dangerous_roots
        print(home.owner_id, "路径回执", [code or "ALLOW" for _, code in table], denied.value.code)


# 函数用途: 稳定段与同一步模型请求复用输入，下一步重新看用户原件和线程失效屏障。
def test_persona_render_calls(homes, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.prompting_parts.builder import _thread_persona_context
    from agent_py_agent.agent.prompting_parts.thread_persona import ThreadPersonaScope

    # 文件先放稳再测第二问，不等待墙钟。下方恢复真实时钟，核实同一步中新写的原件。
    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        repo = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS)
        builder = SimpleNamespace(home_paths=home, persona_repository=repo, config=SimpleNamespace(home_context_enabled=True),
                                  _persona_projection=None)
        scope = ThreadPersonaScope("ask", 0, "profile", ("echo", "native"))
        request = SimpleNamespace(thread_persona=scope)
        home.owner_user_md.write_text("本轮读原文甲。", encoding="utf-8")
        with step_looks.one_step():
            before = _thread_persona_context(builder, request, False)
            assert any("本轮读原文甲" in item for item in before[0])
        with step_looks.one_step():
            with monkeypatch.context() as aged:
                later = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
                aged.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
                stable = _thread_persona_context(builder, request, False)
                with _count_calls(monkeypatch) as calls:
                    assert _thread_persona_context(builder, request, False) == stable
                print(home.owner_id, "复看", calls)
                totals.append(calls.total())
            home.owner_user_md.write_text("本轮读新文乙。", encoding="utf-8")
            assert "本轮读新文乙" in _thread_persona_context(builder, request, False)[1]
        with step_looks.one_step():
            assert "本轮读新文乙" in _thread_persona_context(builder, request, False)[1]
    _bounded("同一步再次渲染", totals, 110)


# 函数用途: 工作区、读写声明和子目录有重合，去重时保留首次出现顺序、相对路径及链接语义。
def test_workspace_root_calls(homes, monkeypatch):
    from agent_py_agent.agent.tooling.registry_invoke import (
        RegistryToolInvokeRequest,
        _workspace_roots_for_invocation,
    )

    totals = []
    for home in homes:
        base = home.owner_workspace_dir
        left, right = base / "left", base / "right"
        left.mkdir()
        right.mkdir()
        link = base / "alias-root"
        link.symlink_to(left, target_is_directory=True)
        boundary = {"allowed_read_roots": [str(base), "alias-root", "left/../right"],
                    "owner_workspace_dir": str(base), "allowed_write_roots": [str(base), "alias-root"],
                    "task_dir": str(left), "task_root": str(left), "task_work_dir": str(left / "work"),
                    "task_output_dir": str(left / "output")}
        request = RegistryToolInvokeRequest("read_file", {}, {}, base, [base, base], None, boundary)
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            assert _workspace_roots_for_invocation(request) == [base, left, right, left / "output", left / "work"]
            print(home.owner_id, "根", calls)
            totals.append(calls.total())
        link.unlink()
        link.symlink_to(right, target_is_directory=True)
        with step_looks.one_step():
            assert _workspace_roots_for_invocation(request) == [base, right, left, left / "output", left / "work"]
    # 链接与含 .. 的名字仍逐级解析，两条特殊路径在深目录下都要计入。
    _bounded("工作区根", totals, 72)


# 函数用途: 工作根的系统别名同一步只读一遍，下一步重看链接。真实 owner 和外部声明仍单独归一。
def test_inherited_root_calls(homes, monkeypatch):
    from agent_py_agent.agent import path_access_policy as policy

    totals = []
    for home in homes:
        base = home.root.parent
        old, new, alias = (base / name for name in ("first", "second", "system-link"))
        old.mkdir()
        new.mkdir()
        alias.symlink_to(old, target_is_directory=True)
        monkeypatch.setattr(policy, "UNINHERITABLE_ROOT_DIRS", ("/", str(alias)))
        declared = [old, new, home.owner_workspace_dir, home.root / "owners/local/elsewhere"]
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            for _ in range(3):
                assert policy.inheritable_declared_work_roots(
                    declared, owner_home=home.owner_home_dir) == [str(new), str(home.owner_workspace_dir)]
            print(home.owner_id, "继承", calls)
            totals.append(calls.total())
        alias.unlink()
        alias.symlink_to(new, target_is_directory=True)
        with step_looks.one_step():
            assert policy.inheritable_declared_work_roots(
                declared, owner_home=home.owner_home_dir) == [str(old), str(home.owner_workspace_dir)]
    _bounded("系统目录别名", totals, 90)


# 函数用途: 交付声明共用目录与文件时只核一遍，同一物理文件仍可从不同声明抵达。
def test_delivery_root_calls(homes, monkeypatch):
    from agent_py_agent.agent.agent_core._finalization_service import _declared_delivery_targets

    totals = []
    for home in homes:
        base = home.owner_workspace_dir / "dest"
        base.mkdir()
        target = base / "result"
        attrs = {"run_workspace": {"output_dir": str(base), "user_requested_output_dir": str(base),
                                   "user_requested_output_path": str(target)}}
        contract = {"task_workspace": {"output_dir": str(base)}, "artifacts": [
            {"allowed_output_roots": [str(base)], "path": str(target), "target_path": str(target)}
            for _ in range(4)
        ]}
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            assert _declared_delivery_targets(attrs, contract) == ((base,), frozenset([target]))
            totals.append(calls.total())
            print(home.owner_id, "交付", calls)
    _bounded("交付声明", totals, 32)


# 函数用途: 晋升和续接各自现查任务目录。上一轮在原处的目录被换掉后，下一轮看到新位置或缺失。
def test_selection_calls(homes, monkeypatch):
    from agent_py_agent.agent.conversation.task_promotion import _selected_task_workspace

    totals = []
    for home in homes:
        base = home.owner_workspace_dir
        task = base / "selected"
        task.mkdir()
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            assert _selected_task_workspace(task) == task
            assert _selected_task_workspace(task / "absent") is None
            print(home.owner_id, "续接", calls)
            totals.append(calls.total())
        target = task.rename(base / "relocated")
        task.symlink_to(target, target_is_directory=True)
        with step_looks.one_step():
            assert _selected_task_workspace(task) == target
            assert _selected_task_workspace(task / ".." / task.name) == target
    _bounded("续接任务目录", totals, 12)


# 函数用途: 重放已提交状态仍须修补缺失的摘要字段值，换成外部目录或别的任务后不能写。
def test_workspace_status_calls(homes, monkeypatch):
    from agent_py_agent.agent.conversation.store_tasks import sync_task_workspace_status

    totals = []
    for home in homes:
        owner = home.owner_home_dir
        task = owner / "runs/2026-12-26/ask"
        directory = task / "work/summaries"
        directory.mkdir(parents=True)
        state = task / "work/state.json"
        summary = directory / "current_summary.md"
        state.write_text(json.dumps(dict(task_id="ask", status="RUNNING", current_step="RUNNING")))
        summary.write_text("- status: RUNNING\n- current_step: RUNNING\n")
        link = ThreadTaskLink("ask-thread", "ask", "状态同步", status="completed", task_path=str(task))
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            sync_task_workspace_status(link, 100, owner_home=str(owner))
            totals.append(calls.total())
            print(home.owner_id, "状态", calls)
        saved = state.read_bytes()
        assert json.loads(saved)["status"] == "DONE"
        summary.write_text("- status: RUNNING\n- current_step: RUNNING\n")
        with step_looks.one_step():
            sync_task_workspace_status(link, 101, owner_home=str(owner))
            assert state.read_bytes() == saved
            assert summary.read_text() == "- status: DONE\n- current_step: DONE\n"
        for unsafe in (b"{", b'{"task_id":"another","status":"RUNNING"}'):
            state.write_bytes(unsafe)
            with step_looks.one_step():
                sync_task_workspace_status(link, 102, owner_home=str(owner))
                assert state.read_bytes() == unsafe
        state.write_bytes(saved)
        summary.unlink()
        external_summary = home.root.parent / "foreign-summary"
        external_summary.write_text("- status: RUNNING\n- current_step: RUNNING\n")
        summary.symlink_to(external_summary)
        with step_looks.one_step():
            sync_task_workspace_status(link, 103, owner_home=str(owner))
            assert external_summary.read_text() == "- status: RUNNING\n- current_step: RUNNING\n"
        outside = home.root.parent / "external"
        (task / "work").rename(outside)
        (task / "work").symlink_to(outside, target_is_directory=True)
        (outside / "state.json").write_text('{"task_id":"ask","status":"RUNNING"}')
        with step_looks.one_step():
            sync_task_workspace_status(link, 104, owner_home=str(owner))
            assert json.loads((outside / "state.json").read_text())["status"] == "RUNNING"
    # 包含持久目录归属校验和提交门内的留存引用复核，飞书目录多两级。
    _bounded("任务状态", totals, 160)


# 函数用途: 复核已读原件还要计算描述符读写位置、取元数据、读正文、关闭和访问检查。
@contextmanager
def _count_source_calls(monkeypatch):
    access, fstat, read, seek, close = os.access, os.fstat, os.read, os.lseek, os.close

    # 函数用途: 统计当前进程权限检查。
    def checked_access(path, mode, *, dir_fd=None, effective_ids=False, follow_symlinks=True):
        if hasattr(_watch, "calls"):
            calls["access"] += 1
        return access(path, mode, dir_fd=dir_fd, effective_ids=effective_ids, follow_symlinks=follow_symlinks)

    # 函数用途: 统计文件句柄元数据读取。
    def checked_fstat(fd):
        if hasattr(_watch, "calls"):
            calls["fstat"] += 1
        return fstat(fd)

    # 函数用途: 统计经描述符读出的正文。
    def checked_read(fd, size):
        if hasattr(_watch, "calls"):
            calls["read"] += 1
        return read(fd, size)

    # 函数用途: 统计描述符重新定位。
    def checked_seek(fd, offset, whence):
        if hasattr(_watch, "calls"):
            calls["lseek"] += 1
        return seek(fd, offset, whence)

    # 函数用途: 统计描述符归还。
    def checked_close(fd):
        if hasattr(_watch, "calls"):
            calls["close"] += 1
        return close(fd)

    with monkeypatch.context() as patch, _count_calls(monkeypatch) as calls:
        for wrapper, name in ((checked_access, "access"), (checked_fstat, "fstat"), (checked_read, "read"),
                              (checked_seek, "lseek"), (checked_close, "close")):
            patch.setattr(os, name, wrapper)
        yield calls


# 函数用途: 同一渲染期间重复消费默认来源，仍需及时拒绝新增硬链接、同文异文件和换过祖先的目录。
def test_active_source_calls(homes, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness

    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        repository = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS)
        source = repository.agents_source
        path = home.owner_agents_md
        path.write_bytes(b"source text")
        with step_looks.one_step():
            with monkeypatch.context() as aged:
                later = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
                aged.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
                metadata = repository.load("agents").agents_source_metadata
                assert metadata["identity"]
                with _count_source_calls(monkeypatch) as calls:
                    source.require_active_permission(metadata)
                    source.require_active_permission(metadata)
                    print(home.owner_id, "活跃身份", calls)
                    totals.append(calls.total())
            alias = path.with_name("another-link")
            os.link(path, alias)
            with pytest.raises(AgentsContractError) as denied:
                source.require_active_permission(metadata)
            assert denied.value.code == "AGENTS_SOURCE_UNSAFE_PATH"
            alias.unlink()
            copy = path.with_name("other-source")
            copy.write_bytes(path.read_bytes())
            copy.replace(path)
            with pytest.raises(AgentsContractError) as denied:
                source.require_active_permission(metadata)
            assert denied.value.code == "AGENTS_SOURCE_IDENTITY_CHANGED"
        with step_looks.one_step():
            metadata = repository.load("agents").agents_source_metadata
            original = path.parent.parent
            moved = original.rename(original.with_name("previous-parent"))
            original.mkdir()
            (moved / path.parent.name).rename(path.parent)
            with pytest.raises(AgentsContractError) as denied:
                source.require_active_permission(metadata)
            assert denied.value.code == "AGENTS_SOURCE_IDENTITY_CHANGED"
    _bounded("默认来源重复消费", totals, 68)


# 函数用途: 授权根去重不能改变声明顺序，owner 内部、宿主目录和其他人的目录均不能变成墙外授权。
def test_external_grant_calls(homes, monkeypatch):
    from agent_py_agent.agent.path_access_policy import granted_external_work_roots

    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        owner = home.owner_home_dir
        first, second = (home.root.parent / name for name in ("external-one", "external-two"))
        first.mkdir()
        second.mkdir()
        roots = [str(first), str(owner), str(home.owner_workspace_dir), str(second), str(home.root)]
        boundary = {"allowed_write_roots": roots, "product_write_roots": [*roots, str(first)]}
        peer = home.root / "owners/local/another"
        boundary["allowed_write_roots"].append(str(peer))
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            assert granted_external_work_roots(boundary, owner) == (first, second)
            print(home.owner_id, "授权根", calls)
            totals.append(calls.total())
        saved = first.rename(first.with_name("original"))
        first.symlink_to(peer, target_is_directory=True)
        with step_looks.one_step():
            assert granted_external_work_roots(boundary, owner) == (second,)
            assert granted_external_work_roots(boundary, "") == ()
            owner_alias = home.root.parent / "owner-alias"
            owner_alias.symlink_to(owner, target_is_directory=True)
            assert granted_external_work_roots({"allowed_write_roots": [owner_alias, saved]}, owner_alias) == (saved,)
    # Linux 逐级打开目录，次数随测试目录的层数多一两次。
    _bounded("墙外授权目录", totals, 48)


# 函数用途: 真实加载后激活同一份文档，覆盖同一步原位等长改写和坏权限文件，不用时间作通过条件。
def test_source_activation_calls(homes, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness

    totals, body_reads = [], []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        source = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS).agents_source
        path = home.owner_agents_md
        path.write_bytes(b"first")
        with step_looks.one_step():
            with monkeypatch.context() as aged:
                later = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
                aged.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
                snapshot = source.load().snapshot
                with _count_source_calls(monkeypatch) as calls:
                    metadata = source.activation_metadata(snapshot)
                    assert metadata["identity"]
                    totals.append(calls.total())
                    print(home.owner_id, "激活", calls)
                    body_reads.append(calls["read"])
            previous = path.stat()
            path.write_bytes(b"other")
            os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            with pytest.raises(AgentsContractError) as denied:
                source.activation_metadata(snapshot)
            assert denied.value.code == "AGENTS_SOURCE_CONTENT_MISMATCH"
            original = home.owner_permissions_json.read_bytes()
            home.owner_permissions_json.write_bytes(b"{")
            try:
                with pytest.raises(AgentsContractError) as revoked:
                    source.require_active_permission(metadata)
                assert revoked.value.code == "AGENTS_SOURCE_PERMISSION_REVOKED"
            finally:
                home.owner_permissions_json.write_bytes(original)
        with step_looks.one_step():
            assert source.load().content == "other"
    _bounded("默认来源激活", totals, 66)
    assert body_reads == [0, 0]


# 函数用途: 本地人格的路径检查和缓存键使用同一规范位置；链接仍不能把另一个用户的正文带进投影。
def test_document_key_calls(homes, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness

    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        repository = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS)
        later = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
        with monkeypatch.context() as aged:
            aged.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
            expected = [repository.load(name) for name in ("soul", "user")]
            with step_looks.one_step(), _count_calls(monkeypatch) as calls:
                assert [repository.load(name) for name in ("soul", "user")] == expected
                print(home.owner_id, "人格键", calls)
                totals.append(calls.total())
        path = home.owner_user_md
        saved = path.rename(path.with_name("saved-user"))
        try:
            path.symlink_to(home.root.parent / "external-user")
            with step_looks.one_step():
                doc = repository.load("user")
                assert not doc.content and doc.diagnostic.state == "security"
        finally:
            path.unlink()
            saved.rename(path)
    _bounded("人格文档键", totals, 8)


# 函数用途: 技术续跑判断和操作核验消费同一次真实工具快照，下一次收口必须重新读取。
def test_closeout_tool_calls(homes, monkeypatch):
    from agent_py_agent.agent.agent_core._finalization_service import FinalizationService
    from agent_py_agent.agent.agent_core._runtime_params import FinalizeContext
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    totals, counts = [], []
    for home, count in zip(homes, (200, 2_000), strict=True):
        monkeypatch.setenv("HOME", str(home.root.parent))
        monkeypatch.setenv("MY_AGENT_HOME", str(home.root))
        config = AgentConfig(model_backend="echo", my_agent_home=str(home.root),
                             conversation_workspace=str(home.owner_home_dir / "conversations"),
                             enable_self_learning=False, technical_cutoff_continuation_enabled=True)
        if home.owner_id != "local/main":
            config.my_agent_owner_provider = "feishu"
            config.my_agent_owner_kind = "user"
            config.my_agent_owner_id = "ou_ask"
        agent = SimpleAgent(config, home.owner_workspace_dir)
        assert agent.home_paths.owner_home_dir == home.owner_home_dir
        store = agent.conversation_store
        bad, error = store.tasks.load_report("damaged")
        assert bad is None and error["error_type"] == "JSONDecodeError"
        assert store.tasks.load(f"closed-{count - 1}").status == "completed"
        thread = store.threads.get_or_create({"canonical_user_id": home.owner_id, "owner_id": home.owner_id})
        link = store.tasks.bind({"thread_id": thread.thread_id, "task_id": "closeout", "goal": "检查", "status": "active"})
        assert store.tasks.load(link.task_id).status == "active"
        registry = agent.tools
        snapshot = registry.runtime_snapshot
        snapshot()
        snapshots = []

        # 函数用途: 只数收口投影读取工具能力的实际文件操作，运行原策略和可用性检查。
        def observe_snapshot():
            with _count_calls(monkeypatch) as calls:
                facts = snapshot()
            snapshots.append(calls.total())
            return facts

        with monkeypatch.context() as watch:
            watch.setattr(registry, "runtime_snapshot", observe_snapshot)
            for turn in ("first", "next"):
                ctx = FinalizeContext(
                    user_prompt="检查", final_prompt="检查", final_response=ModelResponse(text="已检查", backend="echo"),
                    memories=[], executed_tools=["read_file"], archive_tool_calls=[
                        {"tool": "read_file", "parameters": {}, "ok": True, "handler_executed": True}],
                    routed_context=SimpleNamespace(matches=[], required_read_paths=[], candidate_paths=[]),
                    resume_context_result=None, runtime_injections=[], compression_snapshot_id="",
                    compression_snapshot_path="", compression_applied=False, request_id=turn, run_id=turn,
                    task_id=link.task_id, source="background_main_agent", do_save=False, attempt_id=turn,
                    task_attributes={"conversation_thread_id": thread.thread_id, "conversation_task_id": link.task_id},
                    recovery_task_refs=None, recovery_content_paths=None, recovery_next_actions=None)
                with step_looks.one_step():
                    result = FinalizationService(agent).finalize(ctx)
                assert result.operation_verification["operation_count"] == 0
        print(home.owner_id, "收口工具快照", snapshots)
        totals.append(sum(snapshots))
        counts.append(len(snapshots))
    _bounded("两次收口", totals, 175)
    assert counts == [2, 2]


# 函数用途: 声明中相同的配置来源只解析一次，链接切换后仍按当前实际位置保护。
def test_host_source_calls(homes, monkeypatch):
    from agent_py_agent.agent.path_access_policy import (
        configured_host_source_paths,
        custom_hidden_paths,
    )

    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        primary = home.root / "scope-config"
        primary.write_text("{}", encoding="utf-8")
        config = SimpleNamespace(config_path=primary, host_exclusive_path_roots=(str(primary), primary))
        with step_looks.one_step(), _count_calls(monkeypatch) as calls:
            assert configured_host_source_paths(config) == (primary,)
            print(home.owner_id, "配置来源", calls)
            totals.append(calls.total())
        assert custom_hidden_paths(config) == [primary, primary]
        saved = primary.rename(primary.with_name("scope-original"))
        primary.symlink_to(saved)
        with step_looks.one_step():
            assert configured_host_source_paths(config) == (saved,)
            config.config_path = "local"
            with pytest.raises(ValueError, match="HOST_EXCLUSIVE_SOURCE_INVALID"):
                configured_host_source_paths(config)
    _bounded("配置来源", totals, 3)


# 函数用途: 配置目录存在、来源声明尚未创建时，直接使用目录句柄的缺失结果，随后新建的坏记录必须被拒绝。
def test_source_config_absence(homes, monkeypatch):
    from agent_py_agent.agent.capability.agents_source_files import read_source_bytes

    totals = []
    for home in homes:
        monkeypatch.setenv("HOME", str(home.root.parent))
        source = _repository(home, DEFAULT_DANGEROUS_PATH_ROOTS).agents_source
        path = source.config_path
        path.parent.mkdir(exist_ok=True)
        with step_looks.one_step():
            with _count_calls(monkeypatch) as calls:
                for _ in range(3):
                    with pytest.raises(FileNotFoundError):
                        read_source_bytes(path)
                print(home.owner_id, "缺失声明", calls)
                totals.append(calls["os.open"])
            path.write_bytes(b"{")
            try:
                with pytest.raises(AgentsContractError) as denied:
                    source.configuration()
                assert denied.value.code == "AGENTS_SOURCE_CONFIG_INVALID"
            finally:
                path.unlink()
            assert source.configuration().kind == "owner_default"
    _bounded("缺失声明打开次数", totals, 3)
