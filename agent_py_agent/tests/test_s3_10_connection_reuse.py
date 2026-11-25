"""S3-10：放宽连接作用域，减少同线程短时间内对同一库的反复新开。

S3 macOS 门（60 会话）每分钟 connect 只比基线降 12%（门槛 50%），探针全扫的 fstat 远超 1k/s；诊断（s3gate diag5–7、A/B #2）：
- 停泊后续作的一轮带着首片复制的 Context，里面的连接作用域属于首片线程、停泊时已关闭；之后各片每次库访问都只能新开短连接
  （gw-exec 上"借来的作用域"的 connect 几乎全是这种已关闭的旧作用域）。
- usage 排水窗口没有作用域，每批各开一次。
- 投影连接用标准库连接类，作用域归还时一律丢弃，自有作用域里也每次新开、每次借读库头。
- 子代理派工线程没有作用域，一次状态提交里本库的索引日志、控制面投影与任务注册各开一条连接。

锁定：
- 停泊后在另一线程续作：续作片沿用恢复线程此刻的连接作用域，片内对同一库的多次访问只开一次；正常结束与 close 收尾都如此；
  片结束后不留打开的连接。
- usage 排水窗口在本线程自有的作用域里执行，结束后不留作用域。
- 投影连接在自有作用域里复用；无作用域时仍逐次新开（守护）。S3-10h：只对声明 reusable 的开启方，未声明的在作用域里也逐次新开（守护）。
- 子代理保存一次只开一条本库写连接；调用方已有自有作用域时并入，连续两次保存共用同一条。
"""
from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.agent_core import runtime_mixin
from agent_py_agent.agent.conversation.store_usage import UsageProjectionCombiner
from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.runtime_context import ThreadLocalAgentAttribute


class _Agent(runtime_mixin.SimpleAgentRuntimeMixin):
    _current_user_prompt = ThreadLocalAgentAttribute("_current_user_prompt")


def _scope_state():
    scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()
    return scope, scope is not None and sqlite_scope._scope_owned(scope)


# (a) 停泊后在另一线程续作（正常结束 / close 收尾）：续作片沿用恢复线程的作用域，片内两次访问同一库只开一次。
@pytest.mark.parametrize("ending", ["send", "close"])
def test_resumed_turn_reuses_connections_in_the_resuming_threads_scope(tmp_path, monkeypatch, ending):
    path = tmp_path / "turn.db"
    opened = []

    def connect():
        conn = sqlite3.connect(path, factory=sqlite_scope.sqlite_connection_factory())
        opened.append(conn)
        return conn

    def use():
        with sqlite_scope.scoped_connection(path, False, connect) as conn:
            conn.execute("SELECT 1").fetchone()

    def run(agent, prompt, params, *, park):
        use()
        try:
            yield "parked"
            use()
            use()
            return "done"
        finally:
            if ending == "close":
                use()
                use()

    monkeypatch.setattr(runtime_mixin, "_run_scoped_steps", run)
    with sqlite_scope.sqlite_connection_scope(True):  # 首片：如同续作执行体在线程 1 上开的作用域
        turn = _Agent().run_steps("prompt")
        assert next(turn) == "parked"

    def resume():
        with sqlite_scope.sqlite_connection_scope(True):  # 续作片：线程 2 自己的作用域
            if ending == "send":
                with pytest.raises(StopIteration):
                    turn.send(None)
            else:
                turn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(resume).result(timeout=10)
    assert len(opened) == 2, "the resumed segment must reuse one connection from the resuming thread's scope"
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")  # 片结束即随作用域关闭


# (b) usage 排水窗口在自有作用域里执行。
def test_usage_drain_window_runs_in_an_owned_connection_scope(monkeypatch):
    seen = []

    def drain_window(self, repair):
        seen.append(_scope_state())
        return False, None

    monkeypatch.setattr(UsageProjectionCombiner, "_drain_window", drain_window)
    UsageProjectionCombiner()._run(None, time.monotonic() + 1.0)
    assert [owned for _scope, owned in seen] == [True]
    assert sqlite_scope._SQLITE_ACTIVE_SCOPE.get() is None


# (e) 投影连接在自有作用域里可复用：同一作用域内两次读写投影只新开一次、只借读一次库头；无作用域时仍各开一次。
#     S3-10h：只对声明 reusable 的开启方；未声明的在自有作用域里也各开一次。
@pytest.mark.parametrize(("scoped", "reusable"), [(True, True), (False, True), (True, False)],
                         ids=["owned-scope", "no-scope", "not-declared"])
def test_projection_connections_are_reused_inside_an_owned_scope(tmp_path, monkeypatch, scoped, reusable):
    from contextlib import nullcontext

    from agent_py_agent.agent.io import sqlite_probe

    path = tmp_path / "projection.sqlite3"
    with sqlite3.connect(path) as seed:
        seed.execute("CREATE TABLE proof(value INTEGER)")
    seed.close()
    connects, probes = [], []
    real_connect, real_probe = sqlite3.connect, sqlite_probe._opened_sqlite_header

    def counting_connect(*args, **kwargs):
        connects.append(kwargs.get("factory"))
        return real_connect(*args, **kwargs)

    def counting_probe(*args, **kwargs):
        probes.append(args[0])
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    monkeypatch.setattr(sqlite_probe, "_opened_sqlite_header", counting_probe)

    def use():
        with sqlite_scope.scoped_connection(
                path, False, lambda: sqlite_scope.connect_projection_sqlite(path, reusable=reusable)) as conn:
            conn.execute("SELECT count(*) FROM proof").fetchone()

    with sqlite_scope.sqlite_connection_scope(True) if scoped else nullcontext():
        use()
        use()
    assert len(connects) == (1 if scoped and reusable else 2)
    assert len(probes) == len(connects)


# (f) 子代理保存：一次提交只开一条本库写连接（派工线程无作用域时自建，返回前关闭）；
#     调用方已有自有作用域时并入，连续两次保存共用同一条（守护）。
@pytest.mark.parametrize("caller_scope", [False, True], ids=["no-scope", "caller-scope"])
def test_subagent_save_shares_one_local_store_write_connection(tmp_path, monkeypatch, caller_scope):
    from contextlib import nullcontext

    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    local_db = tmp_path / "local.db"
    manager = SubAgentManager(tmp_path / "subagents", local_store=LocalStore(local_db))
    task = manager.create_run(goal="S3-10f", thought="share one connection", plan=["save"])
    manager.save(task)  # 出生、建表与首轮迁移不计
    writes = []
    real_connect = sqlite3.connect

    def counting(database, *args, **kwargs):
        if str(database) == str(local_db):
            writes.append(_scope_state()[1])
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    saves = 2 if caller_scope else 1
    with sqlite_scope.sqlite_connection_scope(True) if caller_scope else nullcontext():
        for status in ("RUNNING", "DONE")[:saves]:
            task.status = status
            manager.save(task)
    assert writes == [True], writes
    assert sqlite_scope._SQLITE_ACTIVE_SCOPE.get() is None
