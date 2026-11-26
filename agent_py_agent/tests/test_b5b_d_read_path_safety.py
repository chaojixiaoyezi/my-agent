# LLM: Batch 5B 复审接受项 D 组（T5B-13/16/17 与 T5B-29 Neon INFO-1）的回归：请求事件流的终态只按发送前最终复核
#   确认的权限投影，投影后降权就重新投影，同值的周期复核不重投影；控制回执解析线程时显式 owner 被拒不借 base 的绑定；
#   冷 owner 只读会话库遇到规范根下的符号链接不跟随，组装 Store 出错同样交回原路径。
#   事件流用真实进度文件与重放读取器，冷读用真实单进程 Gateway 与真实 owner 目录；权限与 owner 物化用替身。
# 模块用途: 回归 B5B-D 组修复。
from __future__ import annotations

from types import SimpleNamespace

from agent_py_agent.agent.auth.epoch import bump_auth_epoch
from agent_py_agent.agent.gateway_parts import (
    control_operation_service,
    owner_conversation_store,
    request_worker,
)
from agent_py_agent.agent.gateway_parts import request_event_routes as routes
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.io.verified_read_cache import resolve_directory_cached
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_s5_3_sse_auth_epoch import (  # noqa: F401 - request_files 是夹具
    _stream,
    _write_rows,
    request_files,
)
from agent_py_agent.tests.test_s57_cold_owner_read_routes import case  # noqa: F401 - case 是夹具

# 一条终态最多允许的投影次数：超过即判为重投影不收敛（防挂死，正常路径一到两次）。
_MAX_PROJECTIONS_COUNT = 4


# LLM: 终态按投影这一刻 _require_access 给出的权限生成；after_first 在第一次投影之后执行（模拟投影与发送之间的降权）。
# 函数用途: 安装记录每次投影所用权限的终态投影替身。
def _project_terminal(monkeypatch, granted, *, after_first=None):
    projections = []

    def result(view, server, *, terminal_only):
        shown = granted["permission"]()
        projections.append(shown.can_access_all_users)
        assert len(projections) <= _MAX_PROJECTIONS_COUNT, "重投影不收敛"
        view.result = {"ok": True, "request_id": "r", "all_users": shown.can_access_all_users}
        if len(projections) == 1 and after_first is not None:
            after_first()

    monkeypatch.setattr(routes, "handle_result", result)
    monkeypatch.setattr(routes, "_require_access", lambda *args: granted["permission"]())
    monkeypatch.setattr(routes, "_request_channel", lambda handler: ("alice", "web"))
    return projections


# LLM: 投影终态之后、发送之前查看者被进程内撤权降级（代次递增）：最终复核拿到降级后的权限，必须按它重新投影，
#   发出的终态不含降权前才看得到的内容。撤修复时最终复核的返回值被丢弃，旧投影原样发出。
# 函数用途: 锁定终态在投影后降权时重新投影。
def test_a_terminal_projected_before_a_downgrade_is_projected_again(request_files, monkeypatch):  # noqa: F811
    _write_rows(request_files, 1)
    high, low = SimpleNamespace(can_access_all_users=True), SimpleNamespace(can_access_all_users=False)
    granted = {"permission": lambda: high}

    def downgrade():
        granted["permission"] = lambda: low
        bump_auth_epoch()

    projections = _project_terminal(monkeypatch, granted, after_first=downgrade)
    _, stream = _stream(request_files, recheck_seconds=3600)
    frames = list(stream)
    assert [frame[0] for frame in frames] == ["heartbeat", "progress", "terminal"], frames
    assert frames[-1][1]["result"]["all_users"] is False, "撤修复：降权前的终态投影原样发出"
    assert projections == [True, False]


# LLM: 每次复核都重做完整授权并返回新的同值权限对象（复核周期为 0）：权限没变，终态只投影一次就发出。
#   按身份比较会把每次复核都当成变化，一直重投影、永不发终态。
# 函数用途: 锁定最终复核按权限的值比较。
def test_an_unchanged_permission_from_a_fresh_recheck_is_not_reprojected(request_files, monkeypatch):  # noqa: F811
    _write_rows(request_files, 1)
    granted = {"permission": lambda: SimpleNamespace(can_access_all_users=True)}
    projections = _project_terminal(monkeypatch, granted)
    _, stream = _stream(request_files, recheck_seconds=0)
    frames = list(stream)
    assert [frame[0] for frame in frames] == ["heartbeat", "progress", "terminal"], frames
    assert frames[-1][1]["result"]["all_users"] is True and projections == [True]


# 函数用途: 给出一个按渠道绑定解析出固定线程的会话库替身。
def _store_with(thread_id):
    return SimpleNamespace(threads=SimpleNamespace(resolve=lambda **_kwargs: SimpleNamespace(thread_id=thread_id)))


# LLM: 显式 owner 冷读不可用、物化又被拒（受管账号、owner 不可用）：线程 id 留空，不能落到 base 的旧渠道绑定上。
#   物化成功时取该 owner 的线程；scope 没有显式 owner 时照旧取 base 的线程。
# 函数用途: 锁定控制回执线程解析不退回 base。
def test_a_refused_explicit_owner_never_borrows_the_base_thread(monkeypatch):
    base = SimpleNamespace(conversation_store=_store_with("base-thread"))
    scope = GatewayControlScope("erin", "local", "shared-name", resolved_owner=OwnerIdentity.provider_user("local", "erin"))
    monkeypatch.setattr(owner_conversation_store, "cold_owner_read_store", lambda *_args: None)

    def refuse(agent, owner):
        raise RuntimeError("owner refused")

    monkeypatch.setattr(request_worker, "_resolve_request_agent_for_owner", refuse)
    assert control_operation_service._control_operation_thread_id(base, scope) == "", "撤修复：拿到 base 的线程"
    monkeypatch.setattr(request_worker, "_resolve_request_agent_for_owner",
                        lambda agent, owner: SimpleNamespace(conversation_store=_store_with("erin-thread")))
    assert control_operation_service._control_operation_thread_id(base, scope) == "erin-thread"
    unscoped = GatewayControlScope("erin", "local", "shared-name")
    assert control_operation_service._control_operation_thread_id(base, unscoped) == "base-thread"


# 函数用途: 构造指向某个本地 owner 的控制 scope。
def _scope(actor):
    return GatewayControlScope(actor, "local", "shared-name", resolved_owner=OwnerIdentity.provider_user("local", actor))


# LLM: mallory 的 owner 目录是指向 alice 目录的符号链接（私有 home 内被放了链接）：冷读不能跟随它读到 alice 的会话库，
#   返回 None 交回原路径（原路径逐级 no-follow 建目录时拒绝该链接）。正常的冷 owner 照旧拿到原路径上的只读会话库。
# 函数用途: 锁定冷 owner 只读会话库不跟随规范根下的符号链接。
def test_a_cold_owner_read_never_follows_a_link_inside_the_private_home(case):  # noqa: F811
    agent = case.server.agent
    alice = owner_conversation_store.cold_owner_read_store(agent, _scope("alice"))
    assert alice is not None and resolve_directory_cached(alice.storage.root) == alice.storage.root
    assert alice.threads.resolve(channel="local", channel_conversation_id="shared-name",
                                 channel_user_id="alice").thread_id == case.threads["alice"].thread_id
    alice_home = resolve_owner_home(case.root, OwnerIdentity.provider_user("local", "alice")).home_dir
    mallory_home = resolve_owner_home(case.root, OwnerIdentity.provider_user("local", "mallory")).home_dir
    mallory_home.symlink_to(alice_home, target_is_directory=True)
    assert owner_conversation_store.cold_owner_read_store(agent, _scope("mallory")) is None, (
        "撤修复：跟随链接读到 alice 的会话库")
    assert case.built() == []


# LLM: 组装 owner home 或会话库时出错（原先在兜底之外，异常直接抛给读入口）：同样返回 None 交回原路径。
# 函数用途: 锁定冷读组装失败时交回原路径。
def test_a_cold_store_assembly_failure_falls_back_to_the_original_path(case, monkeypatch):  # noqa: F811
    def broken(*_args, **_kwargs):
        raise OSError("store assembly failed")

    monkeypatch.setattr(owner_conversation_store, "owner_conversation_store", broken)
    assert owner_conversation_store.cold_owner_read_store(case.server.agent, _scope("alice")) is None
