"""进程目录里的旧命令不随每次准入重读，活跃进程仍逐个查验。"""
import json
import os
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import process_events as events
from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope
from agent_py_agent.tests.test_background_tick_cheap_checks import _running
from agent_py_agent.tests.test_hist_ask import _old


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/example"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_active_lookup(tmp_path, monkeypatch, owner, n):
    home = tmp_path / owner
    root = sessions.process_session_store_root(home, home)
    root.mkdir(parents=True)
    scope = asdict(ProcessActivationScope(owner, str(home), "sample", "a" * 64))
    template = _running(access_scope=dict(owner_id=owner, owner_home=str(home), conversation_id=""),
                        execution_scope=dict(owner_home=str(home), thread_id="", root_task_id="",
                                             run_id="", attempt_id=""))
    for i in range(n):
        path = root / f"bg-{i}.json"
        record = dict(template, session_id=path.stem, status="exited", finished_at=3., exit_code=0)
        if i < 25:
            record = dict(template, session_id=path.stem, activation_scope=scope)
        elif i < 27:
            record = _running(path.stem, pid=os.getpid(), pid_birth_token=events.store_birth(events.process_birth(os.getpid())),
                              completion_target=dict(store_root=str(home), thread_id="thread-a", task_id="task", run_id="run"))
        path.write_text(json.dumps(record))
        _old(path)

    def query():
        with sessions.ProcessSessionStore(root).transaction() as txn:
            return txn.activation_records(scope)

    with sessions.ProcessSessionStore(root).transaction():
        _old(root)
    assert len(query()) == 25
    reads, metadata, resolved, pids = [], [], [], []
    read, listed, resolve, alive = sessions.read_process_record, sessions._listed_metadata, Path.resolve, events._registry_module._pid_alive

    def checked(folder, name, fd):
        metadata.append(name)
        return listed(folder, name, fd)

    def counted(folder, name):
        reads.append(name)
        return read(folder, name)

    def observed(pid):
        pids.append(pid)
        return alive(pid)

    def canonical(path, strict=False):
        if path == root:
            resolved.append(path)
        return resolve(path, strict=strict)

    store = SimpleNamespace(storage=SimpleNamespace(root=home))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home), conversation_store=store)
    assert events._completion_prune_due(store)
    with monkeypatch.context() as watch:
        watch.setattr(sessions, "_listed_metadata", checked)
        watch.setattr(sessions, "read_process_record", counted)
        watch.setattr(Path, "resolve", canonical)
        watch.setattr(events._registry_module, "_pid_alive", observed)
        records = query()
        counts = len(reads), len(metadata)
        assert events.reconcile_process_completions(agent) == 0
    print("activation", n, owner, counts, len(resolved), len(pids))
    assert counts == (0, 25) and len(resolved) <= 2 and pids == [os.getpid()] * 2
    records[0]["access_scope"].clear()
    assert query()[0]["access_scope"]["owner_id"] == owner
    changed = root / "bg-0.json"
    data = json.loads(changed.read_bytes())
    data["stop_requested"] = True
    changed.write_text(json.dumps(data))
    _old(changed)
    assert query()[0]["stop_requested"] is True
    changed.write_text("{")
    with pytest.raises(ValueError, match="目录不可读"):
        query()
