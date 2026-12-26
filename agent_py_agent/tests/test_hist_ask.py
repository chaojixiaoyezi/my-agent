"""同一请求遇到十倍已结历史时，计数核对实际访问与跨进程变化。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict

import pytest

from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope
from agent_py_agent.tests.test_background_tick_cheap_checks import _running
from agent_py_agent.tests.test_hist_question import _other_writer


# 函数用途: 把目录移出粗时间片，不用等待或改产品的可信窗口。
def _old(path):
    os.utime(path, (1, 1))


# 函数用途: 在长时间没有新命令后重新准入，模拟旧进程写入、损坏和修复。
@pytest.mark.parametrize("owner", ["local/main", "feishu/person"])
def test_activation_after_idle(tmp_path, monkeypatch, owner):
    counts = []
    metadata = sessions._listed_metadata
    seen = []

    # 函数用途: 把打开正文前做的逐项核对也记在账上。
    def checked(root, name, dir_fd):
        seen.append(name)
        return metadata(root, name, dir_fd)

    monkeypatch.setattr(sessions, "_listed_metadata", checked)
    for n in (1_000, 10_000):
        home = tmp_path / str(n)
        root = sessions.process_session_store_root(home, home)
        root.mkdir(parents=True)
        scope = asdict(ProcessActivationScope(owner, str(home), "sample", "a" * 64))
        template = _running(status="exited", exit_code=0, finished_at=3.,
                            access_scope=dict(owner_id=owner, owner_home=str(home), conversation_id=""),
                            execution_scope=dict(owner_home=str(home), thread_id="", root_task_id="",
                                                 run_id="", attempt_id=""))
        for i in range(n):
            path = root / f"bg-{i}.json"
            path.write_text(json.dumps(dict(template, session_id=path.stem)))
            _old(path)

        # 函数用途: 每问重新构造库对象，激活查询始终在目录锁内。
        def query():
            with sessions.ProcessSessionStore(root).transaction() as txn:
                return [r["session_id"] for r in txn.activation_records(scope)]

        with sessions.ProcessSessionStore(root).transaction():
            _old(root)
        assert query() == []
        seen.clear()
        later = time.time() + 600
        with monkeypatch.context() as later_clock:
            later_clock.setattr(time, "time", lambda: later)
            assert query() == []
        counts.append(len(seen))
        _other_writer(path, b"{")
        with pytest.raises(ValueError, match="目录不可读"):
            query()
        changed = dict(template, session_id=path.stem, activation_scope=scope, stop_requested=True)
        _other_writer(path, json.dumps(changed).encode())
        assert query() == [path.stem]
        _old(root)
        assert query() == [path.stem]
        seen.clear()
        assert query() == [path.stem] and seen == [path.name]
    print("activation", owner, counts)
    assert counts == [0, 0]
